from __future__ import annotations

import asyncio
import json
import time
import zlib

import httpx
import pytest
import respx

from helpers import no_sleep, run
from insiderdesk.config import Settings
from insiderdesk.http import (
    ConfigurationError,
    HostBlocked,
    Http,
    HTTPError,
    Response,
    count_requests,
    redact_url,
    scrub,
)
from insiderdesk.store import Store

SEC_CONTACT = "Test Operator ops@example.org"


def make(settings: Settings, store: Store | None = None) -> Http:
    return Http(settings, store, sleep=no_sleep)


@respx.mock
def test_sec_contact_goes_to_sec_hosts_only(settings: Settings):
    sec = respx.get("https://www.sec.gov/files/company_tickers.json").mock(
        return_value=httpx.Response(200, json={})
    )
    data = respx.get("https://data.sec.gov/submissions/CIK0000320193.json").mock(
        return_value=httpx.Response(200, json={})
    )
    house = respx.get("https://disclosures-clerk.house.gov/x").mock(
        return_value=httpx.Response(200, text="ok")
    )
    poly = respx.get("https://data-api.polymarket.com/v2/leaderboard").mock(
        return_value=httpx.Response(200, json=[])
    )
    lookalike = respx.get("https://notsec.gov/x").mock(return_value=httpx.Response(200, text="ok"))
    spoof = respx.get("https://www.sec.gov.example.com/x").mock(return_value=httpx.Response(200, text="ok"))

    async def go():
        async with make(settings) as http:
            for url in (
                "https://www.sec.gov/files/company_tickers.json",
                "https://data.sec.gov/submissions/CIK0000320193.json",
                "https://disclosures-clerk.house.gov/x",
                "https://data-api.polymarket.com/v2/leaderboard",
                "https://notsec.gov/x",
                "https://www.sec.gov.example.com/x",
            ):
                await http.get(url)

    run(go())
    assert sec.calls[0].request.headers["User-Agent"] == SEC_CONTACT
    assert data.calls[0].request.headers["User-Agent"] == SEC_CONTACT
    for route in (house, poly, lookalike, spoof):
        ua = route.calls[0].request.headers["User-Agent"]
        assert ua == settings.user_agent
        assert "@" not in ua and "ops" not in ua


@respx.mock
def test_no_sec_host_is_contacted_without_a_declared_contact(tmp_path):
    settings = Settings(sec_user_agent="", db_path=tmp_path / "x.db")
    routes = [
        respx.get(f"https://{host}/x").mock(return_value=httpx.Response(200, json={}))
        for host in ("www.sec.gov", "data.sec.gov", "efts.sec.gov")
    ]
    elsewhere = respx.get("https://example.org/x").mock(return_value=httpx.Response(200, json={}))

    async def go():
        async with make(settings) as http:
            for host in ("www.sec.gov", "data.sec.gov", "efts.sec.gov"):
                with pytest.raises(ConfigurationError, match="SEC_USER_AGENT is not set"):
                    await http.get(f"https://{host}/x")
            await http.get("https://example.org/x")

    run(go())
    assert [r.call_count for r in routes] == [0, 0, 0]
    assert elsewhere.calls[0].request.headers["User-Agent"] == settings.user_agent


def test_a_contact_without_an_address_is_not_a_declaration(tmp_path):
    assert not Settings(sec_user_agent="justaname", db_path=tmp_path / "x.db").sec_contact_declared
    assert not Settings(sec_user_agent="ops@example.org", db_path=tmp_path / "x.db").sec_contact_declared
    assert Settings(sec_user_agent="Ops Desk ops@example.org", db_path=tmp_path / "x.db").sec_contact_declared


@respx.mock
def test_conditional_get_replays_validators_and_reports_304(settings: Settings, store: Store):
    url = "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026FD.zip"
    route = respx.get(url).mock(
        side_effect=[
            httpx.Response(
                200,
                content=b"zipbytes",
                headers={"ETag": '"abc"', "Last-Modified": "Fri, 11 Dec 2026 21:00:00 GMT"},
            ),
            httpx.Response(304),
        ]
    )

    async def go():
        async with make(settings, store) as http:
            first = await http.get(url, conditional=True)
            second = await http.get(url, conditional=True)
            return first, second, http.snapshot()

    first, second, snap = run(go())
    assert first.content == b"zipbytes" and not first.not_modified
    assert second.not_modified and second.content == b""
    sent = route.calls[1].request.headers
    assert sent["If-None-Match"] == '"abc"' and sent["If-Modified-Since"] == "Fri, 11 Dec 2026 21:00:00 GMT"
    assert "If-None-Match" not in route.calls[0].request.headers
    assert snap["hosts"]["disclosures-clerk.house.gov"]["not_modified"] == 1


@respx.mock
def test_retries_then_succeeds_and_honours_retry_after(settings: Settings):
    url = "https://data-api.polymarket.com/v2/trades"
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    respx.get(url).mock(
        side_effect=[
            httpx.Response(502),
            httpx.Response(503, headers={"Retry-After": "7"}),
            httpx.Response(200, json={"ok": 1}),
        ]
    )

    async def go():
        async with Http(settings, sleep=record) as http:
            return await http.get_json(url)

    assert run(go()) == {"ok": 1}
    assert 7.0 in slept


@respx.mock
def test_a_429_from_a_data_source_pauses_the_host_at_once(settings: Settings):
    url = "https://data-api.polymarket.com/v2/activity"
    route = respx.get(url).mock(return_value=httpx.Response(429, headers={"Retry-After": "300"}))
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    async def go():
        async with Http(settings, sleep=record) as http:
            with pytest.raises(HostBlocked) as first:
                await http.get(url)
            with pytest.raises(HostBlocked) as second:
                await http.get(url)
            return first.value, second.value, http.blocked_for(url)

    first, second, blocked = run(go())
    # No retry loop: one request went out, and the Retry-After (longer than the default 120 s
    # cool-down) sets how long the host is left alone.
    assert route.call_count == 1
    assert first.status == 429 and first.retry_in == 300.0 and 299.0 < blocked <= 300.0
    assert second.status == 0
    assert not [s for s in slept if s >= 1.0]


@respx.mock
def test_a_retry_after_cannot_pause_a_host_for_more_than_an_hour(settings: Settings):
    url = "https://gamma-api.polymarket.com/markets/keyset"
    respx.get(url).mock(return_value=httpx.Response(429, headers={"Retry-After": "86400"}))

    async def go():
        async with make(settings) as http:
            with pytest.raises(HostBlocked) as caught:
                await http.get(url)
            return caught.value

    assert run(go()).retry_in == 3600.0


@respx.mock
def test_a_discord_429_is_waited_out_and_the_message_sent_again(settings: Settings):
    url = "https://discord.com/api/webhooks/1/abc"
    route = respx.post(url).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "2"}, json={"retry_after": 2.0}),
            httpx.Response(200, json={"id": "1"}),
        ]
    )
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    async def go():
        async with Http(settings, sleep=record) as http:
            return (await http.post(url, json_body={"content": "x"})).status, http.blocked_for(url)

    assert run(go()) == (200, 0)
    assert route.call_count == 2 and 2.0 in slept


@respx.mock
def test_polymarket_cookies_are_never_stored_or_sent_and_other_cookies_are(settings: Settings):
    poly = respx.get("https://data-api.polymarket.com/v2/leaderboard").mock(
        return_value=httpx.Response(
            200,
            json=[],
            headers=[
                ("Set-Cookie", "__cf_bm=abc123; Domain=.polymarket.com; Path=/; Secure"),
                ("Set-Cookie", "plain=1; Path=/"),
            ],
        )
    )
    senate = respx.get("https://efdsearch.senate.gov/search/").mock(
        return_value=httpx.Response(200, text="ok", headers={"Set-Cookie": "csrftoken=t0k; Path=/"})
    )

    async def go():
        async with make(settings) as http:
            for _ in range(2):
                await http.get("https://data-api.polymarket.com/v2/leaderboard")
                await http.get("https://efdsearch.senate.gov/search/")
            return {(c.domain, c.name) for c in http.cookies.jar}

    stored = run(go())
    assert all("polymarket" not in domain for domain, _ in stored)
    assert "cookie" not in poly.calls[1].request.headers
    # The Senate eFD session still works: its cookie is kept and sent back.
    assert any(name == "csrftoken" for _, name in stored)
    assert senate.calls[1].request.headers.get("cookie") == "csrftoken=t0k"


@respx.mock
def test_refusal_puts_the_host_in_cooldown_instead_of_hammering(settings: Settings):
    route = respx.get("https://www.sec.gov/Archives/x").mock(
        return_value=httpx.Response(403, text="Request Rate Threshold Exceeded")
    )
    other = respx.get("https://data.sec.gov/y").mock(return_value=httpx.Response(200, json={}))

    async def go():
        async with make(settings) as http:
            with pytest.raises(HostBlocked) as first:
                await http.get("https://www.sec.gov/Archives/x")
            with pytest.raises(HostBlocked) as second:
                await http.get("https://www.sec.gov/Archives/x")
            # SEC counts per address: a refusal on www also pauses data.sec.gov.
            with pytest.raises(HostBlocked):
                await http.get("https://data.sec.gov/y")
            return first.value, second.value, http.blocked_for("https://www.sec.gov/z")

    first, second, blocked = run(go())
    assert first.status == 403 and first.retry_in >= 600
    assert second.status == 0  # refused locally; no second request went out
    assert route.call_count == 1 and other.call_count == 0
    assert blocked > 600


@respx.mock
def test_plain_http_errors_raise_without_cooldown(settings: Settings):
    route = respx.get("https://gamma-api.polymarket.com/markets/999").mock(
        return_value=httpx.Response(404, text="nope")
    )

    async def go():
        async with make(settings) as http:
            with pytest.raises(HTTPError) as err:
                await http.get("https://gamma-api.polymarket.com/markets/999")
            allowed = await http.get("https://gamma-api.polymarket.com/markets/999", ok_statuses=(404,))
            return err.value, allowed, http.blocked_for("gamma-api.polymarket.com")

    err, allowed, blocked = run(go())
    assert err.status == 404 and not isinstance(err, HostBlocked)
    assert allowed.status == 404 and blocked == 0
    assert route.call_count == 2


@respx.mock
def test_transport_errors_are_retried_then_reported(settings: Settings):
    route = respx.get("https://efdsearch.senate.gov/search/home/").mock(
        side_effect=httpx.ConnectError("down")
    )

    async def go():
        async with Http(settings, sleep=no_sleep, retries=2) as http:
            with pytest.raises(HTTPError) as err:
                await http.get("https://efdsearch.senate.gov/search/home/")
            return err.value

    err = run(go())
    assert err.status == 0 and "ConnectError" in str(err)
    assert route.call_count == 3


@respx.mock
def test_requests_to_one_host_are_spaced(settings: Settings):
    respx.get("https://efdsearch.senate.gov/a").mock(return_value=httpx.Response(200, text="a"))
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    async def go():
        async with Http(settings, sleep=record) as http:
            for _ in range(3):
                await http.get("https://efdsearch.senate.gov/a")

    run(go())
    # The first request goes immediately; the next two wait for their slot (2s spacing for this host).
    assert len(slept) == 2 and all(1.5 < s <= 4.1 for s in slept)


def test_webhook_urls_are_redacted_in_errors():
    url = "https://discord.com/api/webhooks/123456/SECRET-TOKEN"
    assert redact_url(url) == "https://discord.com/api/webhooks/<redacted>"
    assert "SECRET-TOKEN" not in str(HTTPError(400, url, "bad"))
    assert redact_url("https://www.sec.gov/x?a=1") == "https://www.sec.gov/x?a=1"


def test_settings_repr_never_leaks_secrets(tmp_path):
    s = Settings(
        sec_user_agent=SEC_CONTACT,
        discord_webhook_url="https://discord.com/api/webhooks/1/SECRET",
        db_path=tmp_path / "x.db",
    )
    text = repr(s) + str(s.public_view())
    assert "ops@example.org" not in text and "SECRET" not in text
    assert s.public_view()["sec_user_agent_set"] is True and s.public_view()["discord_webhook_set"] is True


def test_credentials_in_urls_never_reach_a_log_line():
    # Query parameters that carry a key on one API or another lose their value, nothing else changes.
    assert redact_url("https://api.example.org/v1/x?apikey=abc123&page=2") == (
        "https://api.example.org/v1/x?apikey=<redacted>&page=2"
    )
    assert redact_url("https://api.example.org/v1/x?page=2&Token=abc") == (
        "https://api.example.org/v1/x?page=2&Token=<redacted>"
    )
    # user:password@ is dropped, the rest of the address stays readable.
    assert redact_url("https://user:hunter2@rpc.example.org:8443/path?a=1#frag") == (
        "https://rpc.example.org:8443/path?a=1#frag"
    )
    # An address without credentials is returned exactly as it came in.
    plain = "https://data-api.polymarket.com/v2/activity?user=0xabc&limit=50"
    assert redact_url(plain) is plain
    assert redact_url("not a url") == "not a url"
    assert redact_url("https://[bad") == "<unreadable url>"


@respx.mock
def test_a_custom_rpc_address_is_treated_as_a_secret(tmp_path):
    rpc = "https://polygon-rpc.example.net/v2/SECRETKEY1234567890"
    settings = Settings(polygon_rpc_url=rpc, db_path=tmp_path / "x.db")
    respx.post(rpc).mock(return_value=httpx.Response(401, text="invalid key SECRETKEY1234567890"))

    async def go():
        async with make(settings) as http:
            await http.post(rpc, json_body={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber"})

    with pytest.raises(HTTPError) as caught:
        run(go())
    message = str(caught.value)
    assert "SECRETKEY" not in message  # neither from the address nor from the echoed body
    assert "https://polygon-rpc.example.net/<redacted>" in message
    assert redact_url(rpc + "?x=1") == "https://polygon-rpc.example.net/<redacted>"
    # The settings screen says only that a custom endpoint is in use.
    assert settings.public_view()["polygon_rpc"] == "custom"
    assert Settings(db_path=tmp_path / "y.db").public_view()["polygon_rpc"] == "default"
    off = Settings.load({"POLYGON_RPC_URL": "None"}, use_files=False)
    assert (off.polygon_rpc_url, off.public_view()["polygon_rpc"]) == ("none", "off")
    assert "SECRETKEY" not in repr(settings) + str(settings.public_view())


@respx.mock
@pytest.mark.parametrize(
    "rpc",
    [
        "https://shortkey-path.example.net/v2/k3y9",
        "https://shortkey-query.example.net/rpc?apikey=k3y9",
        "https://k3y9@shortkey-user.example.net/",
        "https://me:k3y9@shortkey-pass.example.net/",
    ],
)
def test_a_custom_endpoint_never_has_its_text_quoted_even_with_a_short_key(tmp_path, rpc):
    settings = Settings(polygon_rpc_url=rpc, db_path=tmp_path / "x.db")
    respx.post(rpc).mock(return_value=httpx.Response(401, text=f"bad key k3y9 for {rpc}"))

    async def go():
        async with make(settings) as http:
            await http.post(rpc, json_body={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber"})

    with pytest.raises(HTTPError) as caught:
        run(go())
    message = str(caught.value)
    assert "k3y9" not in message and "not shown" in message
    # An echo of the address anywhere else is blanked too, however short the key in it.
    assert "k3y9" not in scrub(f"node said: {rpc} refused")


def test_a_webhook_token_echoed_by_the_server_is_scrubbed(tmp_path):
    webhook = "https://discord.com/api/webhooks/123456789012345678/TOKEN-abcdefghijklmnop"
    settings = Settings(discord_webhook_url=webhook, db_path=tmp_path / "x.db")

    async def build():
        async with make(settings):
            pass

    run(build())
    error = HTTPError(404, webhook, "Unknown Webhook TOKEN-abcdefghijklmnop")
    assert "TOKEN-abcdefghijklmnop" not in str(error)
    assert "<redacted>" in str(error)


# --- redirects: one site only, identity per hop ------------------------------------------------------
def _moved(status: int, location: str) -> httpx.Response:
    return httpx.Response(status, headers={"Location": location})


@respx.mock
def test_a_redirect_off_sec_gov_is_refused_and_the_contact_never_leaves(settings: Settings):
    respx.get("https://www.sec.gov/cgi-bin/browse-edgar").mock(
        return_value=_moved(302, "https://cdn.example.net/feed.xml")
    )
    elsewhere = respx.get("https://cdn.example.net/feed.xml").mock(return_value=httpx.Response(200, text="x"))

    async def go():
        async with make(settings) as http:
            with pytest.raises(
                HTTPError,
                match=r"redirect to https://cdn\.example\.net/feed\.xml is not followed: it leaves www\.sec\.gov",
            ) as caught:
                await http.get("https://www.sec.gov/cgi-bin/browse-edgar")
            return caught.value

    error = run(go())
    assert error.status == 302 and not elsewhere.called
    assert "ops@example.org" not in str(error)


@respx.mock
def test_redirects_inside_one_site_are_followed_and_each_hop_is_identified_by_its_host(settings: Settings):
    respx.get("https://www.sec.gov/a").mock(return_value=_moved(301, "https://data.sec.gov/b"))
    data = respx.get("https://data.sec.gov/b").mock(return_value=_moved(307, "/c"))
    final = respx.get("https://data.sec.gov/c").mock(return_value=httpx.Response(200, text="done"))
    respx.get("https://data-api.polymarket.com/v2/x").mock(return_value=_moved(308, "/v2/y"))
    poly = respx.get("https://data-api.polymarket.com/v2/y").mock(return_value=httpx.Response(200, json=[]))

    async def go():
        async with make(settings) as http:
            first = await http.get("https://www.sec.gov/a")
            second = await http.get("https://data-api.polymarket.com/v2/x")
            return first, second, http.total_requests

    first, second, total = run(go())
    assert (first.status, first.text, first.url) == (200, "done", "https://data.sec.gov/c")
    assert second.status == 200 and total == 5  # every hop is a request of its own
    assert data.calls[0].request.headers["User-Agent"] == SEC_CONTACT
    assert final.calls[0].request.headers["User-Agent"] == SEC_CONTACT
    assert poly.calls[0].request.headers["User-Agent"] == settings.user_agent


@pytest.mark.parametrize(
    ("method", "status", "location", "refusal"),
    [
        ("GET", 302, "http://data-api.polymarket.com/v2/y", "it drops https"),
        ("POST", 302, "https://data-api.polymarket.com/v2/y", "it would turn the POST into a GET"),
        ("POST", 303, "https://data-api.polymarket.com/v2/y", "it would turn the POST into a GET"),
        ("GET", 302, "https://polymarket.com.example.org/v2/y", "it leaves data-api.polymarket.com"),
        ("GET", 302, "https://gamma-api.polymarket.com/v2/y", "it leaves data-api.polymarket.com"),
    ],
)
@respx.mock
def test_a_redirect_that_changes_the_request_is_refused(
    settings: Settings, method, status, location, refusal
):
    respx.route(method=method, url="https://data-api.polymarket.com/v2/x").mock(
        return_value=_moved(status, location)
    )
    target = respx.route(url__regex=r".*/v2/y$").mock(return_value=httpx.Response(200, json=[]))

    async def go():
        async with make(settings) as http:
            with pytest.raises(HTTPError, match=refusal):
                await http.request(method, "https://data-api.polymarket.com/v2/x", json_body={"a": 1})

    run(go())
    assert not target.called


@respx.mock
def test_a_post_moved_with_307_is_sent_again_with_its_body_and_discords_two_names_are_one_site(
    settings: Settings,
):
    old = "https://discordapp.com/api/webhooks/1/abc"
    respx.post(old).mock(return_value=_moved(307, "https://discord.com/api/webhooks/1/abc"))
    new = respx.post("https://discord.com/api/webhooks/1/abc").mock(return_value=httpx.Response(204))

    async def go():
        async with make(settings) as http:
            return await http.post(old, json_body={"content": "hello"})

    assert run(go()).status == 204
    sent = new.calls[0].request
    assert (sent.method, json.loads(sent.content)) == ("POST", {"content": "hello"})


@respx.mock
def test_a_sixth_redirect_is_refused_and_follow_redirects_false_returns_the_redirect(settings: Settings):
    for i in range(7):
        respx.get(f"https://data-api.polymarket.com/r{i}").mock(
            return_value=_moved(302, f"https://data-api.polymarket.com/r{i + 1}")
        )

    async def go():
        async with make(settings) as http:
            with pytest.raises(HTTPError, match="it is redirect number 6"):
                await http.get("https://data-api.polymarket.com/r0")
            return await http.get("https://data-api.polymarket.com/r0", follow_redirects=False)

    kept = run(go())
    assert kept.status == 302 and kept.headers["Location"] == "https://data-api.polymarket.com/r1"


@pytest.mark.parametrize("offset", [0, 150, 190, 199, 470, 495, 499])
@respx.mock
def test_the_sec_contact_echoed_in_an_error_never_reaches_the_message_or_the_body(settings: Settings, offset):
    """Wherever the echo falls, also across the 200- and 500-character cuts, no piece of it survives."""
    text = "x" * offset + f"blocked: {SEC_CONTACT} " + "y" * 600
    respx.get("https://www.sec.gov/z").mock(return_value=httpx.Response(404, text=text))

    async def go():
        async with make(settings) as http:
            with pytest.raises(HTTPError) as caught:
                await http.get("https://www.sec.gov/z")
            return caught.value

    error = run(go())
    for leaked in ("ops@example", "ops@", "@example.org", "Test Operator ops"):
        assert leaked not in str(error) and leaked not in error.body


@respx.mock
def test_cookie_values_echoed_in_an_error_never_reach_the_message_or_the_body(settings: Settings):
    """An error page that quotes the request back (or the cookie it just set) shows no session key.
    A short value such as a flag is left alone: blanking it would blank common words."""
    respx.get("https://efdsearch.senate.gov/search/").mock(
        return_value=httpx.Response(
            200, text="ok", headers={"Set-Cookie": "sessionid=SESSION-0123456789; Path=/"}
        )
    )

    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            headers={"Set-Cookie": "fresh=FRESH-9876543210; Path=/"},
            text=f"you sent {request.headers.get('cookie')}; now FRESH-9876543210",
        )

    respx.get("https://efdsearch.senate.gov/search/report/").mock(side_effect=echo)

    async def go():
        async with make(settings) as http:
            await http.get("https://efdsearch.senate.gov/search/")
            http.cookies.set("short", "1", domain="efdsearch.senate.gov")
            with pytest.raises(HTTPError) as caught:
                await http.get("https://efdsearch.senate.gov/search/report/", retries=0)
            return caught.value

    error = run(go())
    for text in (str(error), error.body):
        assert "SESSION-0123456789" not in text and "FRESH-9876543210" not in text
        assert "sessionid=<redacted>" in text and "short=1" in text
    assert str(error).startswith("HTTP 502 for https://efdsearch.senate.gov/search/report/: ")
    assert scrub("SESSION-0123456789") == "SESSION-0123456789"  # nothing was remembered for other messages


def test_count_requests_counts_its_block_and_the_tasks_started_in_it(settings: Settings):
    """A request counts in every block it is sent in, tasks started inside included, and in no
    block it was not sent in."""
    import asyncio

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    http = Http(settings, sleep=no_sleep, transport=transport)

    async def go():
        try:
            with count_requests() as outer:
                await http.get("https://example.org/a")
                with count_requests() as inner:
                    await asyncio.gather(http.get("https://example.org/b"), http.get("https://example.net/c"))
                await http.get("https://example.org/d")
            await http.get("https://example.org/e")
            with count_requests() as idle:
                pass
            return outer.requests, inner.requests, idle.requests, http.total_requests
        finally:
            await http.aclose()

    assert run(go()) == (4, 2, 0, 5)


# --- a deadline for every request, and a limit on what it reads ----------------------------------------
class Stream(httpx.AsyncByteStream):
    """A response body served piece by piece, counting what the client pulled from it."""

    def __init__(self, pieces, every: float = 0.0):
        self.pieces = pieces
        self.every = every
        self.served = 0

    async def __aiter__(self):
        for piece in self.pieces:
            await asyncio.sleep(self.every)  # a real network read gives the event loop a turn
            self.served += len(piece)
            yield piece


class Server(httpx.AsyncBaseTransport):
    """A fake server: each request gets ``answer()``, a status, headers and a body stream."""

    def __init__(self, answer, headers_after: float = 0.0):
        self.answer = answer
        self.headers_after = headers_after
        self.requests = 0
        self.streams: list[Stream] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if self.headers_after:
            await asyncio.sleep(self.headers_after)
        status, headers, stream = self.answer()
        self.streams.append(stream)
        return httpx.Response(status, headers=headers, stream=stream)


def forever(piece: bytes, *, pieces: int = 2_000_000):
    """``piece`` again and again: endless for any client that respects a limit."""
    for _ in range(pieces):
        yield piece


def trickle() -> tuple[int, dict[str, str], Stream]:
    """An answer that never ends, one byte every 50 ms: no single read ever waits long."""
    return 200, {"Content-Type": "text/plain"}, Stream(forever(b"x"), every=0.05)


def guarded(coro, seconds: float = 3.0):
    """Run ``coro``, failing the test (asyncio.TimeoutError) if it is still running after ``seconds``."""
    return run(asyncio.wait_for(coro, seconds))


def test_a_trickling_server_cannot_hold_a_request_past_its_deadline(settings: Settings):
    server = Server(trickle)
    http = Http(settings, sleep=no_sleep, transport=server, retries=3)
    http.deadline = 0.5

    async def go():
        try:
            with pytest.raises(HTTPError) as err:
                await http.get("https://disclosures-clerk.house.gov/slow")
            return err.value
        finally:
            await http.aclose()

    started = time.monotonic()
    err = guarded(go())
    assert time.monotonic() - started < 2.0
    assert type(err).__name__ == "DeadlineExceeded" and err.status == 0
    assert str(err).startswith("HTTP 0 for https://disclosures-clerk.house.gov/slow: 'DeadlineExceeded: ")
    assert "within 0.5 s" in str(err)
    assert server.requests == 1  # the deadline is spent: no retry


def test_a_server_that_never_answers_is_abandoned_at_the_deadline(settings: Settings):
    server = Server(lambda: (200, {}, Stream([b"late"])), headers_after=30.0)
    http = Http(settings, sleep=no_sleep, transport=server)
    http.deadline = 0.3

    async def go():
        try:
            with pytest.raises(HTTPError) as err:
                await http.get("https://efdsearch.senate.gov/search/home/")
            return err.value
        finally:
            await http.aclose()

    err = guarded(go())
    assert type(err).__name__ == "DeadlineExceeded" and err.status == 0 and server.requests == 1


def test_the_deadline_covers_every_attempt_together(settings: Settings):
    server = Server(lambda: (503, {}, Stream([b"busy"])), headers_after=0.2)
    http = Http(settings, sleep=no_sleep, transport=server, retries=10)
    http.deadline = 0.5

    async def go():
        try:
            with pytest.raises(HTTPError) as err:
                await http.get("https://data-api.polymarket.com/v2/leaderboard")
            return err.value
        finally:
            await http.aclose()

    err = guarded(go())
    assert type(err).__name__ == "DeadlineExceeded"
    assert 2 <= server.requests <= 4  # not the eleven attempts the retries alone would allow


def test_the_clients_own_pauses_do_not_count_against_the_deadline(settings: Settings):
    answers = iter([(429, {"Retry-After": "1"}, Stream([b"slow down"])), (200, {}, Stream([b"{}"]))])
    server = Server(lambda: next(answers))

    async def pause(_seconds: float) -> None:
        await asyncio.sleep(0.4)  # Discord's Retry-After, honoured; longer than the deadline below

    http = Http(settings, sleep=pause, transport=server, deadline=0.3)

    async def go():
        try:
            return await http.get("https://discord.com/api/webhooks/1/abc")
        finally:
            await http.aclose()

    assert guarded(go()).status == 200 and server.requests == 2


def test_a_trickling_server_cannot_hold_a_bot_past_the_deadline(settings: Settings, store: Store):
    from insiderdesk.engine import Engine
    from insiderdesk.models import BOT_CONGRESS

    http = Http(settings, store, sleep=no_sleep, transport=Server(trickle))
    http.deadline = 0.5

    class Stub:
        def enabled(self):
            return True, ""

        async def run_once(self):
            await http.get("https://disclosures-clerk.house.gov/public_disc/financial-pdfs/2026FD.zip")
            raise AssertionError("the trickle never ends")

    engine = Engine(settings, store=store, http=http, bots={BOT_CONGRESS: Stub()})

    async def go():
        try:
            return await engine.run_bot(BOT_CONGRESS)
        finally:
            await http.aclose()

    started = time.monotonic()
    assert guarded(go()) is None
    assert time.monotonic() - started < 2.0
    (record,) = store.query("SELECT ok, error FROM bot_runs")
    assert record["ok"] == 0 and "DeadlineExceeded" in record["error"]


def test_a_body_longer_than_the_limit_is_not_read_to_the_end(settings: Settings):
    piece = b"y" * 65536
    server = Server(lambda: (200, {}, Stream([piece] * 160)))  # 10 MiB, sent without a length
    http = Http(settings, sleep=no_sleep, transport=server)
    http.max_bytes = 1 << 20

    async def go():
        try:
            with pytest.raises(HTTPError) as err:
                await http.get("https://unitedstates.github.io/congress-legislators/legislators-current.json")
            return err.value
        finally:
            await http.aclose()

    err = guarded(go())
    assert type(err).__name__ == "BodyTooLarge" and err.status == 0
    assert "longer than the 1,048,576 bytes accepted" in str(err)
    assert server.streams[0].served <= (1 << 20) + len(piece)  # it stopped at the limit
    assert server.requests == 1  # a body that is too long is not asked for again


def test_a_declared_length_over_the_limit_is_refused_before_a_byte_is_read(settings: Settings):
    body = b"z" * (2 << 20)
    server = Server(lambda: (200, {"Content-Length": str(len(body))}, Stream([body])))
    http = Http(settings, sleep=no_sleep, transport=server)
    http.max_bytes = 1 << 20

    async def go():
        try:
            with pytest.raises(HTTPError) as err:
                await http.get("https://www.example.org/big.json")
            return err.value
        finally:
            await http.aclose()

    err = guarded(go())
    assert type(err).__name__ == "BodyTooLarge"
    assert "declares 2,097,152 bytes, more than the 1,048,576 accepted" in str(err)
    assert server.streams[0].served == 0


def gzip_of_zeros(size: int) -> bytes:
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)  # gzip framing
    block = bytes(1 << 20)
    packed = [packer.compress(block) for _ in range(size >> 20)]
    return b"".join([*packed, packer.flush()])


def test_a_compressed_body_is_measured_after_decompression(settings: Settings):
    bomb = gzip_of_zeros(16 << 20)  # 16 MiB of zeros in about 16 KB
    headers = {"Content-Encoding": "gzip", "Content-Length": str(len(bomb))}
    server = Server(lambda: (200, headers, Stream([bomb[i : i + 4096] for i in range(0, len(bomb), 4096)])))
    http = Http(settings, sleep=no_sleep, transport=server)
    http.max_bytes = 4 << 20

    async def go():
        try:
            with pytest.raises(HTTPError) as err:
                await http.get("https://gamma-api.polymarket.com/events/1")
            return err.value
        finally:
            await http.aclose()

    err = guarded(go())
    assert type(err).__name__ == "BodyTooLarge" and "4,194,304 bytes" in str(err)
    assert server.streams[0].served < len(bomb)  # not inflated to the end either
    # Inflated a piece at a time, never far past the limit: one 4 KB piece holds about 4 MB.
    assert server.streams[0].served <= len(bomb) // 4 + 4096


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw deflate", "identity"])
def test_compressed_answers_are_read_in_full_below_the_limit(settings: Settings, encoding: str):
    text = json.dumps([{"row": n, "name": "Example Corp"} for n in range(20000)]).encode()
    packer = {"gzip": lambda: zlib.compressobj(6, zlib.DEFLATED, 31),
              "deflate": lambda: zlib.compressobj(6, zlib.DEFLATED, 15),
              "raw deflate": lambda: zlib.compressobj(6, zlib.DEFLATED, -15)}  # fmt: skip
    if encoding == "identity":
        body, headers = text, {}
    else:
        z = packer[encoding]()
        body = z.compress(text) + z.flush()
        headers = {"Content-Encoding": encoding.split()[-1]}
    pieces = [body[i : i + 1000] for i in range(0, len(body), 1000)]
    server = Server(lambda: (200, headers, Stream(pieces)))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server, max_bytes=len(text)) as http:
            return await http.get("https://gamma-api.polymarket.com/events")

    assert guarded(go()).content == text


def test_a_broken_compressed_answer_is_a_decoding_error(settings: Settings):
    server = Server(lambda: (200, {"Content-Encoding": "gzip"}, Stream([b"\x1f\x8b not gzip at all"])))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server) as http:
            with pytest.raises(httpx.DecodingError):
                await http.get("https://gamma-api.polymarket.com/events")

    guarded(go())


def test_an_endless_error_page_is_cut_short_not_read_to_the_end(settings: Settings):
    server = Server(lambda: (500, {}, Stream(forever(b"<p>error</p>"))))
    http = Http(settings, sleep=no_sleep, transport=server, retries=0)

    async def go():
        try:
            with pytest.raises(HTTPError) as err:
                await http.get("https://data.sec.gov/submissions/CIK0000320193.json")
            return err.value
        finally:
            await http.aclose()

    err = guarded(go(), 5.0)
    assert err.status == 500 and err.body.startswith("<p>error</p>") and len(err.body) <= 500


def test_large_legitimate_downloads_fit_and_a_caller_can_raise_the_limit(settings: Settings):
    from insiderdesk import http as http_module
    from insiderdesk.sources import form4_xml, house, house_pdf

    # The largest answer seen from any source is legislators-historical.json, about 13.5 MB; the
    # House and Form 4 readers keep their own, lower limits and their own messages.
    own_limits = (house.MAX_INDEX_ZIP_BYTES, house.MAX_SEARCH_BYTES, house_pdf.MAX_PDF_BYTES,
                  form4_xml.MAX_DOCUMENT_BYTES)  # fmt: skip
    assert http_module.DEFAULT_MAX_BYTES > max(own_limits) > 14_000_000
    assert http_module.DEFAULT_DEADLINE >= 120.0

    big = b"[" + b"0," * (7 << 20) + b"0]"  # about 14 MiB, sent in 64 KiB pieces, with its length
    pieces = [big[i : i + 65536] for i in range(0, len(big), 65536)]
    server = Server(lambda: (200, {"Content-Length": str(len(big))}, Stream(pieces)))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server) as http:
            whole = await http.get(
                "https://unitedstates.github.io/congress-legislators/legislators-historical.json"
            )
            http.max_bytes = 1 << 20
            raised = await http.get("https://unitedstates.github.io/x.json", max_bytes=len(big))
            with pytest.raises(HTTPError):
                await http.get("https://unitedstates.github.io/y.json")
            return whole, raised

    whole, raised = guarded(go(), 10.0)
    assert whole.content == big and raised.content == big


# --- content codings: one gzip or deflate layer, inflated here, and nothing else ------------------------
def _peak_bytes(coro) -> tuple[object, int]:
    """Run ``coro`` and return its result with the most memory Python held at once while it ran."""
    import tracemalloc

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        result = guarded(coro, 20.0)
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("encoding", ["gzip, gzip", "deflate, gzip", "br", "zstd"])
def test_a_body_in_codings_the_client_never_asked_for_is_not_decoded(settings: Settings, encoding: str):
    """R3H-05: httpx's decoders inflated a whole network read through every layer before the limit was
    checked, so 1.5 KB sent as 'gzip, gzip' took 1.6 GB of memory. Such a body is now not decoded."""
    inner = gzip_of_zeros(64 << 20)  # 64 MiB of zeros
    packer = zlib.compressobj(9, zlib.DEFLATED, 31)
    outer = packer.compress(inner) + packer.flush()  # gzipped twice: a few KB on the wire
    headers = {"Content-Encoding": encoding, "Content-Length": str(len(outer))}
    server = Server(lambda: (200, headers, Stream([outer])))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server, max_bytes=1 << 20) as http:
            with pytest.raises(HTTPError) as err:
                await http.get("https://gamma-api.polymarket.com/events/1")
            return err.value

    err, peak = _peak_bytes(go())
    assert peak < 8 << 20, f"{peak:,} bytes held while refusing a body of {len(outer):,} bytes"
    assert type(err).__name__ == "UnsupportedEncoding" and err.status == 0
    assert repr(encoding) in str(err) and "not decoded" in str(err)
    assert server.requests == 1  # not asked for again


@pytest.mark.parametrize("encoding", ["gzip, identity", "identity, gzip", " GZIP ", "x-gzip"])
def test_identity_in_a_coding_list_changes_nothing_and_the_limit_still_bounds_memory(
    settings: Settings, encoding: str
):
    """R3H-03: 'gzip, identity' went through httpx's decoders as well (158 MB where 'gzip' took 93)."""
    text = json.dumps([{"row": n} for n in range(5000)]).encode()
    z = zlib.compressobj(6, zlib.DEFLATED, 31)
    small = z.compress(text) + z.flush()
    bomb = gzip_of_zeros(64 << 20)  # one 64 KB piece of it holds 64 MiB
    answers = iter([small, bomb])
    server = Server(lambda: (200, {"Content-Encoding": encoding}, Stream([next(answers)])))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server, max_bytes=1 << 20) as http:
            read = await http.get("https://gamma-api.polymarket.com/events")
            with pytest.raises(HTTPError) as err:
                await http.get("https://gamma-api.polymarket.com/events/2")
            return read.content, err.value

    (content, err), peak = _peak_bytes(go())
    assert content == text
    assert type(err).__name__ == "BodyTooLarge"
    assert peak < 16 << 20, f"{peak:,} bytes held for a limit of 1 MiB"


def test_an_empty_body_with_a_coding_the_client_does_not_read_is_fine(settings: Settings):
    server = Server(lambda: (204, {"Content-Encoding": "gzip, gzip"}, Stream([])))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server) as http:
            return await http.get("https://discord.com/api/webhooks/1/abc")

    assert guarded(go()).status == 204


# --- a refusal is decided by its status line --------------------------------------------------------
class _Broken(httpx.AsyncByteStream):
    """A page whose connection drops after its first piece."""

    async def __aiter__(self):
        yield b"<p>Request Rate Threshold Exceeded"
        raise httpx.ReadError("connection reset")


@pytest.mark.parametrize("page", ["slow", "broken", "undecodable"])
def test_a_refusal_pauses_the_host_whatever_happens_to_its_page(settings: Settings, page: str):
    """R3H-06: the page of a 403 was read before the refusal was acted on, so a page that trickled
    past the deadline gave DeadlineExceeded and no cool-down, and one that broke off was retried."""

    def answer():
        if page == "slow":
            return 403, {}, Stream(forever(b"x"), every=0.05)
        if page == "broken":
            return 403, {}, _Broken()
        return 403, {"Content-Encoding": "br"}, Stream([b"\x8b\x02\x80refused\x03"])

    server = Server(answer)
    http = Http(settings, sleep=no_sleep, transport=server, retries=3, deadline=0.5)

    async def go():
        try:
            with pytest.raises(HostBlocked) as first:
                await http.get("https://efts.sec.gov/LATEST/search-index?q=x")
            with pytest.raises(HostBlocked) as second:
                await http.get("https://www.sec.gov/cgi-bin/browse-edgar")
            return first.value, second.value, http.blocked_for("www.sec.gov")
        finally:
            await http.aclose()

    first, second, blocked = guarded(go())
    assert first.status == 403 and first.retry_in >= 600 and blocked > 600
    assert second.status == 0 and server.requests == 1  # neither asked again nor retried
    assert (
        first.body
        == {"slow": first.body, "broken": "<p>Request Rate Threshold Exceeded", "undecodable": ""}[page]
    )
    if page == "slow":
        assert set(first.body) <= {"x"} and len(first.body) <= 500


def test_a_429_with_a_slow_page_keeps_its_retry_after(settings: Settings):
    server = Server(lambda: (429, {"Retry-After": "300"}, Stream(forever(b"slow down "), every=0.05)))
    http = Http(settings, sleep=no_sleep, transport=server, deadline=0.3)

    async def go():
        try:
            with pytest.raises(HostBlocked) as err:
                await http.get("https://data-api.polymarket.com/v2/activity")
            return err.value, http.blocked_for("data-api.polymarket.com")
        finally:
            await http.aclose()

    err, blocked = guarded(go())
    assert err.status == 429 and err.retry_in == 300.0 and 299.0 < blocked <= 300.0


def test_an_error_page_that_breaks_off_still_reports_its_status(settings: Settings):
    server = Server(lambda: (404, {}, _Broken()))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server, retries=3) as http:
            with pytest.raises(HTTPError) as err:
                await http.get("https://gamma-api.polymarket.com/markets/999")
            return err.value

    err = guarded(go())
    assert err.status == 404 and not isinstance(err, HostBlocked) and server.requests == 1


# --- header digits are outside text -----------------------------------------------------------------
@pytest.mark.parametrize("value", ["²", "٣", "1²", "9" * 5000])
def test_a_retry_after_that_is_not_plain_digits_is_never_a_crash(settings: Settings, value: str):
    """R3H-02: str.isdigit() accepts '²', which float() refuses, so a 503 or 429 answered with
    'Retry-After: ²' raised ValueError out of the request instead of an HTTPError."""
    header = [("Retry-After", value.encode())]  # as a server sends it: bytes, here UTF-8
    answers = iter([(503, header, Stream([b"busy"])), (200, {}, Stream([b"{}"]))])
    retried = Server(lambda: next(answers))
    refused = Server(lambda: (429, header, Stream([b"slow down"])))
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    async def go():
        async with Http(settings, sleep=record, transport=retried) as http:
            answer = await http.get("https://data-api.polymarket.com/v2/trades")
        async with Http(settings, sleep=record, transport=refused) as http:
            with pytest.raises(HostBlocked) as err:
                await http.get("https://data-api.polymarket.com/v2/activity")
        return answer, err.value

    answer, err = guarded(go())
    assert answer.status == 200 and retried.requests == 2
    plain = value.isascii()
    assert max(slept) == (120.0 if plain else max(slept)) and max(slept) <= 120.0
    assert err.status == 429 and err.retry_in == (3600.0 if plain else 120.0)


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"Retry-After": "nan"}, b"{}"),
        ({"Retry-After": "inf"}, b"{}"),
        ({}, b'{"retry_after": NaN}'),  # Python's json reads NaN, which is not JSON
        ({}, b'{"retry_after": true}'),
    ],
    ids=["nan-header", "inf-header", "nan-body", "bool-body"],
)
def test_discord_rate_limit_waits_only_for_a_plain_number(settings: Settings, headers, body):
    """R3H-02: float() took 'nan', and asyncio.sleep(nan) raises on Python 3.13 and never returns on
    3.10, so one odd 429 could stop BRIEF for good."""
    import math

    from insiderdesk.sources import discord

    answers = iter([(429, {**headers, "Content-Type": "application/json"}, Stream([body])),
                    (200, {"Content-Type": "application/json"}, Stream([b'{"id": "1"}']))])  # fmt: skip
    server = Server(lambda: next(answers))
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    async def go():
        async with Http(settings, sleep=record, transport=server) as http:
            return await discord.send(http, "https://discord.com/api/webhooks/1/abc", "a brief")

    assert guarded(go()) == {"id": "1"} and server.requests == 2
    assert slept and all(math.isfinite(s) and 0 <= s <= discord.RATE_LIMIT_MAX_WAIT for s in slept)
    assert 1.0 in slept  # none of them is a number of seconds: the default wait (beside the pacing)


def test_a_declared_length_too_long_to_be_a_number_is_not_a_crash(settings: Settings):
    server = Server(lambda: (200, {"Content-Length": "9" * 5000}, Stream([b"{}"])))

    async def go():
        async with Http(settings, sleep=no_sleep, transport=server) as http:
            return await http.get("https://gamma-api.polymarket.com/events/3")

    assert guarded(go()).content == b"{}"


# --- a redirect that is followed hands its connection back -------------------------------------------
def test_a_followed_redirect_hands_its_connection_back_to_the_pool(settings: Settings):
    """R3H-08: the 3xx answer was closed unread, so httpcore dropped its connection and every hop
    opened a new one. A real local server counts the connections."""
    connections: list[int] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.append(1)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                path = head.split(b" ", 2)[1]
                if path == b"/old":
                    writer.write(b"HTTP/1.1 302 Found\r\nLocation: /new\r\nContent-Length: 5\r\n\r\nmoved")
                else:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def go():
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            # An explicit transport, so that no proxy from the environment is used for 127.0.0.1.
            async with Http(settings, sleep=no_sleep, transport=httpx.AsyncHTTPTransport()) as http:
                first = await http.get(f"http://127.0.0.1:{port}/old")
                second = await http.get(f"http://127.0.0.1:{port}/old")
            return first.content, second.content
        finally:
            server.close()
            await server.wait_closed()

    assert guarded(go(), 10.0) == (b"ok", b"ok")
    assert len(connections) == 1


# --- an answer whose status line has decided is read for seconds, not for the whole deadline ----------
def test_a_refusal_whose_page_takes_the_whole_deadline_still_pauses_the_host_after_it(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    """R4H-01: the cool-down began at the status line and the page was read after it, so a page that
    trickled for the whole deadline used up a cool-down no longer than that (two minutes each by
    default): the caller heard of the refusal once it was over, and the next call asked again."""
    from insiderdesk import http as http_module

    monkeypatch.setattr(http_module, "DEFAULT_COOLDOWN", 1.0)  # as long as the deadline below
    server = Server(lambda: (403, {}, Stream(forever(b"x"), every=0.05)))
    http = Http(settings, sleep=no_sleep, transport=server, retries=3, deadline=1.0)

    async def go():
        try:
            with pytest.raises(HostBlocked) as first:
                await http.get("https://data-api.polymarket.com/v2/activity")
            blocked = http.blocked_for("data-api.polymarket.com")
            with pytest.raises(HostBlocked) as second:
                await http.get("https://data-api.polymarket.com/v2/activity")
            return first.value, blocked, second.value
        finally:
            await http.aclose()

    first, blocked, second = guarded(go())
    assert first.status == 403 and first.retry_in == 1.0 and 0.5 < blocked <= 1.0
    assert second.status == 0 and server.requests == 1  # the second call sent nothing


def test_a_refusal_whose_page_trickles_is_reported_in_seconds_not_at_the_deadline(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    """R4H-01: the page was read for as long as the request's deadline allowed (two minutes by
    default), holding the caller all that time for an outcome its status line had decided."""
    from insiderdesk import http as http_module

    monkeypatch.setattr(http_module, "ERROR_PAGE_SECONDS", 0.3)
    server = Server(lambda: (403, {}, Stream(forever(b"x"), every=0.05)))
    http = Http(settings, sleep=no_sleep, transport=server)  # the default deadline

    async def go():
        try:
            with pytest.raises(HostBlocked) as err:
                await http.get("https://data-api.polymarket.com/v2/activity")
            return err.value, http.blocked_for("data-api.polymarket.com")
        finally:
            await http.aclose()

    started = time.monotonic()
    err, blocked = guarded(go())
    assert time.monotonic() - started < 2.0
    assert err.status == 403 and err.retry_in == 120.0 and 119.0 < blocked <= 120.0
    assert set(err.body) <= {"x"}  # the start of the page, as far as it came


@pytest.mark.parametrize("page", ["slow", "broken", "undecodable", "long"])
def test_an_error_status_the_caller_takes_comes_back_with_the_start_of_its_page(
    settings: Settings, page: str
):
    """R4H-02: a 4xx listed in ``ok_statuses`` (the House and Senate clients list their refusals there
    and keep their own pause) had its page read like an answer, for the whole deadline: one that
    trickled gave DeadlineExceeded, one that broke off was retried and one in a coding this client
    does not read was refused, so the caller never saw the status it decides on."""
    from insiderdesk.http import ERROR_BODY_BYTES

    def answer():
        if page == "slow":
            return 403, {}, Stream(forever(b"x"), every=0.05)
        if page == "broken":
            return 403, {}, _Broken()
        if page == "undecodable":
            return 403, {"Content-Encoding": "br"}, Stream([b"\x8b\x02\x80refused\x03"])
        return 403, {}, Stream(forever(b"<p>refused</p>", pieces=10_000))  # 140 KB

    server = Server(answer)
    http = Http(settings, sleep=no_sleep, transport=server, retries=3, deadline=0.5)

    async def go():
        try:
            return await http.post("https://disclosures-clerk.house.gov/search", ok_statuses=(403, 407, 429))
        finally:
            await http.aclose()

    resp = guarded(go())
    assert resp.status == 403 and server.requests == 1
    assert http.blocked_for("disclosures-clerk.house.gov") == 0  # the caller keeps the pause
    if page == "slow":
        assert set(resp.content) <= set(b"x")
    else:
        expected = {"broken": b"<p>Request Rate Threshold Exceeded", "undecodable": b""}
        assert resp.content == expected.get(page, (b"<p>refused</p>" * 10_000)[:ERROR_BODY_BYTES])


def test_a_redirect_whose_body_trickles_is_still_followed(settings: Settings):
    """R4H-03: since R3H-08 the body of a redirect is read before the next hop, and it was read for as
    long as the deadline allowed, so a 3xx whose body trickled (or had no length and stayed open) left
    nothing of the deadline for the hop it pointed to: DeadlineExceeded instead of the answer."""
    answers = iter(
        [(302, {"Location": "/new"}, Stream(forever(b"x"), every=0.05)), (200, {}, Stream([b"ok"]))]
    )
    server = Server(lambda: next(answers))
    http = Http(settings, sleep=no_sleep, transport=server, deadline=1.0)

    async def go():
        try:
            return await http.get("https://gamma-api.polymarket.com/old")
        finally:
            await http.aclose()

    resp = guarded(go())
    assert (resp.status, resp.content, resp.url) == (200, b"ok", "https://gamma-api.polymarket.com/new")
    assert server.requests == 2


@pytest.mark.parametrize(
    ("asked", "waited"), [("9" * 400, 120.0), ("-" + "9" * 400, 0.0)], ids=["huge", "huge-negative"]
)
def test_discord_rate_limit_waits_the_capped_time_for_a_huge_integer(
    settings: Settings, asked: str, waited: float
):
    """R4H-04: math.isfinite() turns an integer into a float first, which a 400-digit one cannot be,
    so a 429 whose body held '"retry_after": 999...' raised OverflowError out of send()."""
    from insiderdesk.sources import discord

    body = b'{"retry_after": ' + asked.encode() + b"}"
    answers = iter([(429, {"Content-Type": "application/json"}, Stream([body])),
                    (200, {"Content-Type": "application/json"}, Stream([b'{"id": "1"}']))])  # fmt: skip
    server = Server(lambda: next(answers))
    slept: list[float] = []

    async def record(seconds: float) -> None:
        slept.append(seconds)

    async def go():
        async with Http(settings, sleep=record, transport=server) as http:
            return await discord.send(http, "https://discord.com/api/webhooks/1/abc", "a brief")

    assert guarded(go()) == {"id": "1"} and server.requests == 2
    assert waited in slept  # beside the pacing, which never sleeps for 0 s or for two minutes


# --- a redirect that comes back unfollowed is decided by its status line -------------------------------
@pytest.mark.parametrize(
    ("status", "headers", "follow"),
    [
        (302, {"Location": "https://example.org/challenge"}, False),  # the caller follows no redirect
        (302, {}, None),  # nowhere to go
        (300, {"Location": "/choice"}, None),  # not a redirect this client follows
    ],
    ids=["not-followed", "no-location", "300"],
)
def test_a_redirect_that_comes_back_is_read_for_seconds_not_for_the_deadline(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, status: int, headers: dict, follow: bool | None
):
    """R5H-01: a 3xx that came back was read like an answer, for the whole deadline, though every caller
    goes by its status and Location alone (EDGAR, the House, the Senate, the roster): one whose body
    trickled ended as DeadlineExceeded, so the Senate's refusal by redirect paused nothing."""
    from insiderdesk import http as http_module

    monkeypatch.setattr(http_module, "ERROR_PAGE_SECONDS", 0.3)
    server = Server(lambda: (status, headers, Stream(forever(b"x"), every=0.05)))
    http = Http(settings, sleep=no_sleep, transport=server)  # the default deadline

    async def go():
        try:
            return await http.get(
                "https://disclosures-clerk.house.gov/public_disc/x", follow_redirects=follow
            )
        finally:
            await http.aclose()

    started = time.monotonic()
    resp = guarded(go())
    assert time.monotonic() - started < 2.0
    assert resp.status == status and set(resp.content) <= set(b"x") and server.requests == 1


# --- a longer pause that a request in flight set is kept ----------------------------------------------
class _TwoInFlight(httpx.AsyncBaseTransport):
    """``/late`` is answered 403 only once ``/early`` has been answered 429 with Retry-After 3600."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.late_sent = asyncio.Event()
        self.early_answered = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == "/late":
            self.late_sent.set()
            await self.early_answered.wait()
            return httpx.Response(403, content=b"refused")
        return httpx.Response(429, headers={"Retry-After": "3600"}, content=b"slow down")


def test_a_refusal_never_shortens_the_longer_pause_a_request_in_flight_set(settings: Settings):
    """R5H-02 (the rule came with R4H-01, untested): two requests to one host are in flight; the
    first answer is a 429 asking for an hour, the second a 403. The 403's own two minutes replaced
    the hour, at its status line and again after its page."""

    async def go():
        server = _TwoInFlight()
        async with Http(settings, sleep=no_sleep, transport=server, retries=0) as http:

            async def late():
                with pytest.raises(HostBlocked) as err:
                    await http.get("https://data-api.polymarket.com/late")
                return err.value

            async def early():
                await server.late_sent.wait()  # the 403 is already on its way: the host was not paused
                try:
                    with pytest.raises(HostBlocked) as err:
                        await http.get("https://data-api.polymarket.com/early")
                finally:
                    server.early_answered.set()
                return err.value

            refused_late, refused_early = await asyncio.gather(late(), early())
            return refused_late, refused_early, http.blocked_for("data-api.polymarket.com"), server.paths

    late, early, blocked, paths = guarded(go())
    assert paths == ["/late", "/early"]
    assert (early.status, early.retry_in) == (429, 3600.0)
    assert late.status == 403 and late.retry_in > 3000 and blocked > 3000


# --- the page of an error status the caller takes gets longer, within the deadline ---------------------
def test_an_error_status_the_caller_takes_gets_longer_for_its_page_but_not_the_whole_deadline(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    """R5H-03: the page of a 4xx listed in ``ok_statuses`` got the five seconds of a page whose status
    line decides, but such a caller may tell its answers apart by the page: the Senate's CSRF page
    (its words 829 bytes in) became a refusal, paused for a day, on a line slower than about 170
    bytes a second. It now gets OK_STATUS_PAGE_SECONDS, and a page that never ends is still cut there."""
    from insiderdesk import http as http_module

    monkeypatch.setattr(http_module, "ERROR_PAGE_SECONDS", 0.1)
    monkeypatch.setattr(http_module, "OK_STATUS_PAGE_SECONDS", 1.5)
    page = b"<h1>Forbidden (403)</h1><p>CSRF verification failed. Request aborted.</p>"
    answers = iter(
        [
            (403, {}, Stream([page[:20], page[20:]], every=0.25)),  # whole after half a second
            (403, {}, Stream(forever(b"x"), every=0.05)),  # never whole
        ]
    )
    server = Server(lambda: next(answers))
    http = Http(settings, sleep=no_sleep, transport=server)  # the default deadline
    url = "https://efdsearch.senate.gov/search/report/data/"

    async def go():
        try:
            whole = await http.post(url, ok_statuses=(403,))
            started = time.monotonic()
            endless = await http.post(url, ok_statuses=(403,))
            return whole, endless, time.monotonic() - started
        finally:
            await http.aclose()

    whole, endless, took = guarded(go(), 6.0)
    assert (whole.status, whole.content) == (403, page)
    assert endless.status == 403 and set(endless.content) <= set(b"x") and 1.4 < took < 3.5
    assert http.blocked_for(url) == 0 and server.requests == 2


def test_a_body_nested_deeper_than_the_json_parser_goes_is_invalid_json():
    """json.loads raises RecursionError, not ValueError, for an array nested a hundred thousand deep. It
    escaped Response.json, so a caller that handles HTTPError for a body that is not JSON did not catch it."""
    deep = Response(200, "https://example.org/data", httpx.Headers(), b"[" * 100_000)
    with pytest.raises(HTTPError, match="invalid JSON"):
        deep.json()
