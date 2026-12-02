"""Check v2 formats, direct API redirects and deployment-specific capabilities."""
import asyncio
import json

import httpx
import pytest

from geowebcollector import Status
from geowebcollector.acquisition import FirecrawlConfig, FirecrawlProvider

from test_acquisition import CONTEXT, URL, config, job, page, public_dns


def test_structured_json_requires_ai_rights_and_deployment_support():
    async def scenario():
        def respond(request):
            options = json.loads(request.content)
            assert options["checkPromptInjection"] is True
            assert options["formats"] == ["markdown", "html", {
                "type": "json", "schema": {"type": "object"},
            }]
            return httpx.Response(200, json={
                **page(html="<h1>Menu</h1>", json={"values": [{"amount": 2}]}),
                "creditsUsed": 9,
            })

        wire = httpx.MockTransport(respond)
        original = job(include_html=True, json_schema={"type": "object"})
        grant = original.authorization
        approved = original.model_copy(update={"authorization": grant.model_copy(update={
            "rights": grant.rights.model_copy(update={"ai_process": "allowed"}),
        })})
        async with FirecrawlProvider(config(), transport=wire, resolver=public_dns) as provider:
            assert (await provider.acquire(original, CONTEXT)).status == Status.unauthorized
            result = await provider.acquire(approved, CONTEXT)
            assert result.status == Status.ok
            assert result.data.pages[0].html == "<h1>Menu</h1>"
            assert result.data.pages[0].structured_data["values"][0]["amount"] == 2
            assert result.data.usage.reserved_credits == result.data.usage.reported_credits == 9
            assert result.model_dump(mode="json")["data"]["pages"][0]["structured_data"] == {
                "values": [{"amount": 2}],
            }
        self_hosted = config(base_url="https://self.example.org", self_hosted_egress_confirmed=True)
        async with FirecrawlProvider(
            self_hosted, transport=wire, resolver=public_dns,
        ) as provider:
            result = await provider.acquire(approved, CONTEXT)
            assert result.status == Status.unsupported
            assert result.data.usage.requests == 0
    asyncio.run(scenario())


def test_bounded_pdf_text_and_partial_coverage():
    async def scenario():
        def respond(request):
            assert json.loads(request.content)["parsers"] == [
                {"type": "pdf", "mode": "fast", "maxPages": 2},
            ]
            return httpx.Response(200, json=page(markdown="PDF text", metadata={
                "url": URL, "contentType": "application/pdf", "numPages": 2, "totalPages": 4,
            }))

        async with FirecrawlProvider(
            config(), transport=httpx.MockTransport(respond), resolver=public_dns,
        ) as provider:
            result = await provider.acquire(job(pdf_max_pages=2), CONTEXT)
            assert result.status == Status.partial
            assert result.data.pages[0].markdown == "PDF text"
            assert result.data.pages[0].issues[0].code == "pdf_complete_coverage_unverified"
            assert result.data.usage.reserved_credits == 3
    asyncio.run(scenario())


@pytest.mark.parametrize(("http_status", "status"), [
    (302, Status.unauthorized), (402, Status.budget_exhausted), (503, Status.unavailable),
])
def test_api_failures_never_follow_redirects_or_use_fallback(http_status, status):
    async def scenario():
        calls = []

        def respond(request):
            calls.append(request)
            return httpx.Response(http_status, headers={"Location": "https://api.firecrawl.dev/v2/scrape"})

        settings = config(base_url="https://self.example.org", self_hosted_egress_confirmed=True)
        async with FirecrawlProvider(
            settings, transport=httpx.MockTransport(respond), resolver=public_dns,
        ) as provider:
            result = await provider.acquire(job(), CONTEXT)
            assert result.status == status
            assert len(calls) == 1
            assert calls[0].url.host == "self.example.org"
    asyncio.run(scenario())


def test_cloud_origin_is_canonical_and_secrets_are_hidden():
    assert FirecrawlConfig(base_url="https://API.FIRECRAWL.DEV.:443/v2").cloud
    with pytest.raises(ValueError):
        FirecrawlConfig(base_url="https://bücher.example.org")
    with pytest.raises(ValueError) as error:
        FirecrawlConfig(api_key='invalid"private-key')
    assert "private-key" not in str(error.value)


def test_reflected_credential_is_never_returned():
    async def scenario():
        wire = httpx.MockTransport(
            lambda _: httpx.Response(200, json=page(markdown="reflected test-key")),
        )
        async with FirecrawlProvider(config(), transport=wire, resolver=public_dns) as provider:
            result = await provider.acquire(job(), CONTEXT)
            assert result.status == Status.unavailable
            assert "test-key" not in result.model_dump_json()
    asyncio.run(scenario())


def test_retry_after_applies_to_concurrent_jobs():
    async def scenario():
        first_sent = asyncio.Event()
        release_first = asyncio.Event()
        calls = 0

        async def respond(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_sent.set()
                await release_first.wait()
                return httpx.Response(429, headers={"Retry-After": "2"})
            return httpx.Response(200, json=page())

        async with FirecrawlProvider(
            config(requests_per_minute=600, timeout_seconds=1),
            transport=httpx.MockTransport(respond), resolver=public_dns,
        ) as provider:
            first = asyncio.create_task(provider.acquire(job(), CONTEXT))
            await first_sent.wait()
            second = asyncio.create_task(provider.acquire(job(), CONTEXT))
            await asyncio.sleep(0.03)
            release_first.set()
            one, two = await asyncio.gather(first, second)
            assert one.status == Status.rate_limited
            assert two.status == Status.timeout
            assert calls == 1
    asyncio.run(scenario())


def test_map_retains_only_public_same_origin_evidence():
    async def scenario():
        wire = httpx.MockTransport(lambda _: httpx.Response(200, json={
            "success": True, "links": [{"url": URL, "title": "Menu"}],
        }))
        async with FirecrawlProvider(config(), transport=wire, resolver=public_dns) as provider:
            result = await provider.acquire(job(operation="map"), CONTEXT)
            assert result.status == Status.ok
            assert result.data.links[0].url == URL
            assert result.evidence[0].source_ref == URL
    asyncio.run(scenario())
