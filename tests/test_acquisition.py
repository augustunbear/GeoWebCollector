"""Mock Firecrawl v2 and exercise the public acquisition boundary."""
import asyncio
import json

import httpx
import pytest

from geowebcollector import Permission, RequestContext, Rights, Status
from geowebcollector.acquisition import (
    AcquisitionJob, Authorization, FirecrawlConfig, FirecrawlProvider,
)

URL = "https://example.org/menu"
SECOND = "https://example.org/about"
CONTEXT = RequestContext(request_id="job")
ALLOWED = Permission.allowed


def job(**overrides):
    args = {
        "operation": "scrape",
        "urls": (URL,),
        "purpose": "website-audit",
        "authorization": Authorization(
            tenant_id="one",
            origins=("https://example.org",),
            rights=Rights(use=ALLOWED, acquire=ALLOWED, external_process=ALLOWED,
                          cache=ALLOWED, retain=ALLOWED,
                          permitted_purpose="website-audit"),
        ),
    }
    return AcquisitionJob(**{**args, **overrides})


async def public_dns(host):
    return ["93.184.215.14"]


def config(**overrides):
    return FirecrawlConfig(**{
        "enabled": True, "api_key": "test-key", "cloud_no_overage": True, "cloud_target_limits_accepted": True,
        "daily_budget": 100, "requests_per_minute": 60000, **overrides,
    })


def page(url=URL, **data):
    return {"success": True, "data": {
        "markdown": "# menu", "metadata": {"sourceURL": URL, "url": url,
                                           "title": "Menu", "statusCode": 200},
        **data,
    }}


def test_cloud_and_self_hosted_wire_contract():
    async def scenario():
        def respond(request):
            body = json.loads(request.content)
            assert body["url"] == URL
            assert body["storeInCache"] is False
            assert body["maxAge"] == 0
            assert body["proxy"] == "basic"
            assert body["parsers"] == []
            if request.url.host == "api.firecrawl.dev":
                assert request.headers["authorization"] == "Bearer test-key"
                assert request.url.path == "/v2/scrape"
            else:
                assert "authorization" not in request.headers
                assert str(request.url) == "http://127.0.0.1:3002/v2/scrape"
            return httpx.Response(200, json=page())
        for cfg in (
            config(),
            config(base_url="http://127.0.0.1:3002/v2/", api_key=None,
                   allow_anonymous=True, self_hosted_egress_confirmed=True),
        ):
            async with FirecrawlProvider(cfg, transport=httpx.MockTransport(respond),
                                         resolver=public_dns) as provider:
                result = await provider.acquire(job(), CONTEXT)
                assert result.status == Status.ok
                assert result.data.pages[0].final_url == URL
                assert result.data.pages[0].content_hash
                assert result.data.usage.requests == 1
                assert result.evidence[0].rights == job().authorization.rights
    asyncio.run(scenario())


@pytest.mark.parametrize(("changes", "acquisition", "status"), [
    ({"enabled": False}, job(), Status.disabled),
    ({"api_key": None, "allow_anonymous": True}, job(), Status.unconfigured),
    ({"cloud_no_overage": False}, job(), Status.unconfigured),
    ({"cloud_target_limits_accepted": False}, job(), Status.unconfigured),
    ({"base_url": "https://self.example.org"}, job(), Status.unconfigured),
    ({}, job(purpose="another-purpose"), Status.unauthorized),
    ({}, job(operation="search"), Status.unsupported),
    ({}, job(operation="monitor"), Status.unsupported),
    ({}, job(urls=("http://127.0.0.1",)), Status.invalid_input),
    ({}, job(urls=("https://example.org/menu?token=private",)), Status.invalid_input),
    ({"daily_budget": 0}, job(), Status.budget_exhausted),
])
def test_preflight_sends_no_requests(changes, acquisition, status):
    async def scenario():
        def respond(call):
            pytest.fail("unexpected provider request")
        async with FirecrawlProvider(config(**changes), transport=httpx.MockTransport(respond),
                                     resolver=public_dns) as provider:
            result = await provider.acquire(acquisition, CONTEXT)
            assert result.status == status
            assert result.data.usage.requests == 0
    asyncio.run(scenario())


def test_crawl_filters_discovery_and_returns_partial_with_per_url_evidence():
    async def scenario():
        def respond(request):
            payload = json.loads(request.content)
            if request.url.path == "/v2/map":
                assert payload["limit"] == 3
                assert not payload["includeSubdomains"]
                return httpx.Response(200, json={"success": True, "links": [
                    {"url": SECOND}, {"url": "https://elsewhere.example.org/"},
                ]})
            if payload["url"] == SECOND:
                return httpx.Response(200, json=page("http://127.0.0.1/private"))
            return httpx.Response(200, json=page())
        async with FirecrawlProvider(config(), transport=httpx.MockTransport(respond),
                                     resolver=public_dns) as provider:
            result = await provider.acquire(job(operation="crawl", limit=3), CONTEXT)
            assert result.status == Status.partial
            assert [item.requested_url for item in result.data.pages] == [URL, SECOND]
            assert result.data.pages[1].status == Status.unauthorized
            assert len(result.evidence) == 1
            assert result.data.usage.requests == 3
    asyncio.run(scenario())


def test_cache_honors_tenant_rights_and_budget():
    async def scenario():
        async with FirecrawlProvider(config(daily_budget=1, cache_ttl=60),
                                     transport=httpx.MockTransport(
                                         lambda _: httpx.Response(200, json=page())),
                                     resolver=public_dns) as provider:
            request = job()
            first = await provider.acquire(request, CONTEXT)
            second = await provider.acquire(request, RequestContext(request_id="new"))
            assert first.status == second.status == Status.ok
            assert second.data.usage.requests == 0
            assert second.data.usage.cache_hits == 1
            for update in ({"tenant_id": "two"},
                           {"rights": request.authorization.rights.model_copy(
                               update={"cache": Permission.denied})}):
                isolated = request.model_copy(update={
                    "authorization": request.authorization.model_copy(update=update)})
                assert (await provider.acquire(isolated, CONTEXT)).status == Status.budget_exhausted
    asyncio.run(scenario())


def test_rate_limit_retries_and_charges_attempts():
    async def scenario():
        calls = 0

        def respond(request):
            nonlocal calls
            calls += 1
            return httpx.Response(429, headers={"Retry-After": "0"},
                                  json={"error": "must not leak test-key"})
        async with FirecrawlProvider(config(), transport=httpx.MockTransport(respond),
                                     resolver=public_dns) as provider:
            result = await provider.acquire(job(), CONTEXT)
            assert result.status == Status.rate_limited
            assert result.data.usage.requests == calls == 2
            assert "test-key" not in result.model_dump_json()
    asyncio.run(scenario())


def test_dns_private_no_network():
    async def private_dns(host):
        return ["93.184.215.14", "10.0.0.1"]

    async def scenario():
        async with FirecrawlProvider(config(), resolver=private_dns) as provider:
            result = await provider.acquire(job(), CONTEXT)
            assert result.status == Status.invalid_input
            assert result.data.usage.requests == 0
    asyncio.run(scenario())


def test_timeout_and_cancellation():
    async def scenario():
        def respond(request):
            raise httpx.ReadTimeout("secret error", request=request)
        async with FirecrawlProvider(config(), transport=httpx.MockTransport(respond),
                                     resolver=public_dns) as provider:
            result = await provider.acquire(job(), CONTEXT)
            assert result.status == Status.timeout
            assert result.data.usage.requests == 1

        entered = asyncio.Event()
        async def hold(request):
            entered.set()
            await asyncio.Event().wait()

        async with FirecrawlProvider(config(), transport=httpx.MockTransport(hold),
                                     resolver=public_dns) as provider:
            task = asyncio.create_task(provider.acquire(job(), CONTEXT))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(scenario())
