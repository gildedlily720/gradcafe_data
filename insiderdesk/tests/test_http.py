from __future__ import annotations

import json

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
