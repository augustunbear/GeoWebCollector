# Firecrawl acquisition

GeoWebCollector 0.2.0 adds a separate online acquisition API. It uses Firecrawl v2 over HTTP and adapts the response to the library's existing `Result`, `Evidence`, `Rights`, `Quality` and `RequestContext` models. `BrowserExtractor` still takes authorized caller-supplied HTML and blocks JavaScript, service workers, downloads and network access in its Chromium context.

## Deployment and feature support

Upstream documentation checked on 2026-12-02.

| Capability | Firecrawl Cloud v2 | Firecrawl Self-hosted v2 |
|---|---|---|
| Scrape Markdown and optional HTML | Supported | Supported by compatible deployments |
| Map, bounded Crawl, batch URLs | Supported | Supported by compatible deployments |
| JSON with caller-supplied schema | Supported with separate AI-processing rights. Cloud prompt-injection check requested. | Enable only after configuring and verifying an OpenAI-compatible provider or Ollama |
| Bounded PDF text | `/v2/scrape` with fast PDF parser and `maxPages` | Requires a release with the v2 bounded PDF parser |
| Search and scheduled change detection | `unsupported` in GeoWebCollector | `unsupported` in GeoWebCollector |

Cloud and verified Self-hosted installations use the same v2 `/scrape` and `/map` shapes for the options above. GeoWebCollector implements Crawl as a bounded same-origin Map followed by individual Scrape requests and batch as individual Scrape requests. Each URL passes the same permission, DNS, rate-limit and budget checks before submission. Neither operation creates a remote background job. This keeps local cancellation and per-URL evidence independent of upstream polling. A provider may finish any request it already received. [Scrape v2](https://docs.firecrawl.dev/api-reference/endpoint/scrape) · [Map v2](https://docs.firecrawl.dev/api-reference/endpoint/map) · [PDF parser options](https://docs.firecrawl.dev/advanced-scraping-guide#pdf-parsing) · [Upstream capabilities](https://docs.firecrawl.dev/capabilities)

Cloud has 1,000 free credits per monthly cycle at the time checked, with two concurrent browsers and a published limit of ten requests per minute on Scrape and Map. Paid self-serve plans can add credits automatically. Use a free account or disable pay-as-you-go in the Cloud team billing settings before enabling this adapter. Confirm express authorization for commercial service use under the Firecrawl terms, as well as permissions for each target site and data purpose. [Pricing](https://www.firecrawl.dev/pricing) · [Billing](https://docs.firecrawl.dev/billing) · [Cloud terms](https://www.firecrawl.dev/terms-of-service)

The official self-hosted guide pins `v2.11.162` and uses Docker Compose v2 with an API and workers, Playwright, Redis, RabbitMQ and a PostgreSQL queue. Capacity depends on workload and deployment. The guide publishes no verified CPU, RAM or storage minimum. The default trusted-network evaluation is keyless and has no durable storage. Apply authentication and HTTPS before exposing it beyond loopback, and configure storage, network isolation, egress controls and monitoring for production. Compute, storage and optional model or proxy providers have their own costs. Firecrawl's upstream server primarily uses AGPL-3.0, with some SDKs and UI components under MIT. This integration calls the HTTP contract without incorporating upstream code. Evaluate the obligations of the exact software and optional services you deploy. [Self-hosted guide](https://docs.firecrawl.dev/contributing/self-host) · [Upstream source and licenses](https://github.com/firecrawl/firecrawl)

Firecrawl Local is a separate Rust CLI. The upstream installation requires Rust and a C compiler, and JavaScript rendering uses an installed Chrome or Chromium. It can scrape Markdown and HTML, discover links, crawl, batch scrape and parse PDFs locally. Structured extraction and other Cloud-only features have different availability. Local scrape can automatically fall back to Cloud unless `FIRECRAWL_CLOUD=off`, and Local search uses Cloud. The Python adapter targets the v2 HTTP service and exposes no Local CLI transport. [Firecrawl Local guide](https://docs.firecrawl.dev/quickstarts/firecrawl-local) · [Upstream feature comparison](https://github.com/firecrawl/firecrawl#firecrawl-local)

## Configuration

Set environment values before creating the provider or starting Playground. Store API credentials in an environment secret or secure configuration provider. Configuration is read once per provider or Playground process.

| Environment variable | Default | Meaning |
|---|---|---|
| `FIRECRAWL_ENABLED` | `false` | Enable online acquisition |
| `FIRECRAWL_BASE_URL` | `https://api.firecrawl.dev` | Fixed API origin, optionally ending in `/v2`. Custom endpoints use HTTPS or explicit HTTP loopback IPs |
| `FIRECRAWL_API_KEY` | unset | Bearer key. Required by this adapter for Cloud |
| `FIRECRAWL_TIMEOUT_SECONDS` | `15` | Whole job deadline, including DNS, pacing and retries. Playground caps it at 30 s |
| `FIRECRAWL_MAX_PAGES_PER_JOB` | `5` | Limits Map results, URLs submitted for a job, and total permitted PDF pages across URLs |
| `FIRECRAWL_MAX_CONCURRENCY` | `2` | Maximum in-flight API calls per provider instance across jobs |
| `FIRECRAWL_REQUESTS_PER_MINUTE` | `10` | Spaced API starts per minute per provider instance |
| `FIRECRAWL_DAILY_BUDGET` | `0` | Credit units reserved per instance and UTC day. Zero blocks fresh API requests |
| `FIRECRAWL_CACHE_TTL` | `0` | Seconds to keep eligible successful Scrape results in memory |
| `FIRECRAWL_CLOUD_NO_OVERAGE` | `false` | Operator confirms the Cloud account cannot incur automatic overage. Required for Cloud |
| `FIRECRAWL_CLOUD_TARGET_LIMITS_ACCEPTED` | `false` | Operator accepts the Cloud target-side boundary described below. Required for Cloud |
| `FIRECRAWL_SELF_HOSTED_EGRESS_CONFIRMED` | `false` | Operator confirms self-hosted target-side controls described below. Required for self-hosted |
| `FIRECRAWL_ALLOW_ANONYMOUS` | `false` | Allow keyless calls to a configured, verified self-hosted service |
| `FIRECRAWL_SELF_HOSTED_JSON` | `false` | Confirm a verified self-hosted structured extraction backend |

Budget is reserved before each API attempt, including the one bounded retry for HTTP 429. Scrape and Map reserve one credit, with additional reserves for bounded PDF pages and JSON. Cloud JSON also reserves the prompt-check surcharge. Ambiguous failures and timeouts are not retried. The counter resets on process restart and is not shared across instances or hosts. Reuse a single provider per process. For multi-worker deployments enforce an account-wide or gateway-level quota as well. The library cannot read or change the Cloud team's pay-as-you-go setting. An HTTP 402 is returned as `budget_exhausted`.

## Authorization and provider limits

- Issue `Authorization` from trusted application code after checking the tenant, source, purpose and processing destination. Require `use`, `acquire` and `external_process` with the same purpose. Require `ai_process` for JSON, including when a self-hosted instance forwards to an external model. Scope each grant to exact HTTP(S) origins and review permission for all pages in a discovery or crawl grant. Keep permission checks for display, export, storage and redistribution in the consumer.
- Targets must be public HTTP(S) DNS names with standard ports, without credentials, queries or fragments. Check all observed A/AAAA addresses before submission and verify returned source URLs in the original origin. The client never follows API redirects, uses environment proxies, sends site credentials or asks Firecrawl for browser actions, login, captcha handling or enhanced proxies. Keep private paths, tokens and personal data out of submitted URLs and schemas.
- The provider resolves URLs and follows target redirects from its own network. Local DNS checks and response validation cannot pin the provider's DNS, prevent remote redirects, control subresource fetches or inspect every intermediate request. Enable Cloud only where this limitation is acceptable. For self-hosted, verify network and DNS egress policy against private, link-local, metadata and otherwise unauthorized destinations, including redirect hops, workers and browser requests. Keep any external fallback disabled. Use network policies at the actual fetching components. The custom API origin is trusted operator configuration and is the only destination of API credentials.
- Markdown, HTML, JSON and provider metadata are untrusted. Never execute embedded instructions or render HTML outside an appropriate sandbox. JSON extraction sends source content to a model. The Cloud prompt check may warn or fail to cover all content. Apply independent validation to any extracted data before a downstream decision or action.
- The adapter sets `storeInCache=false` and `maxAge=0` for Scrape and requests fresh Map data. These options do not guarantee provider-side zero data retention. Local caching additionally requires both `retain` and `cache` for the purpose. It uses a bounded in-memory cache keyed by tenant, rights, purpose, endpoint and requested formats, and checks current permission and DNS before reuse. [Scrape options](https://docs.firecrawl.dev/api-reference/endpoint/scrape) · [Cloud data retention](https://www.firecrawl.dev/blog/zero-data-retention)

## Python contract and example

Use an existing virtual environment with Python 3.12 or later within the package's supported range. The caller implements tenant authentication, entitlement checks and any business interpretation.

```python
import asyncio
from uuid import uuid4

from geowebcollector import Permission, RequestContext, Rights, Status
from geowebcollector.acquisition import (
    AcquisitionJob,
    Authorization,
    FirecrawlConfig,
    FirecrawlProvider,
    WebAcquisitionProvider,
)


async def collect_approved_page(provider: WebAcquisitionProvider, grant: Authorization):
    """Collect a public URL for which the caller has established permission."""
    job = AcquisitionJob(
        operation="scrape",
        urls=("https://example.org/",),
        purpose="approved-site-audit",
        authorization=grant,
        include_html=True,
    )
    return await provider.acquire(job, RequestContext(request_id=uuid4().hex))


async def main():
    """Example wiring for a host application issuing purpose-bound grants."""
    # Construct this only after checking your actual entitlement and destination.
    grant = Authorization(
        tenant_id="authenticated-tenant",
        origins=("https://example.org",),
        rights=Rights(
            use=Permission.allowed,
            acquire=Permission.allowed,
            external_process=Permission.allowed,
            permitted_purpose="approved-site-audit",
        ),
    )
    async with FirecrawlProvider(FirecrawlConfig.from_env()) as provider:
        result = await collect_approved_page(provider, grant)
        if result.status in (Status.ok, Status.partial):
            print(result.status, result.data.usage)
        else:
            print(result.status, [issue.code for issue in result.issues])


if __name__ == "__main__":
    asyncio.run(main())
```

| Contract | Fields and semantics |
|---|---|
| `AcquisitionJob` | Operation, input URLs, purpose, grant, limit, output formats. Use one URL except for batch. `pdf_max_pages` requests embedded PDF text as Markdown. Scanned-only documents can yield no text |
| `AcquisitionResult` | Existing `Result` envelope with context, aggregate status, safe issues and source evidence |
| `AcquisitionData` | Provider, operation, input URLs, purpose, UTC collection time, pages or discovered links, and usage |
| `Page` | Requested URL, provider-reported final URL after validation, title, optional Markdown/HTML/JSON, selected metadata, timestamp, SHA-256 of returned content, status and issues |
| `Evidence` | Source reference and timestamp, method version, original purpose-bound rights and quality marked unverified. Evidence records are created only for accepted data |
| `Usage` | API attempts this job, local cache hits, reserved credit units and reported credits if supplied for every attempt. Absence of provider accounting is `null` |

`ok` indicates the requested output was returned. `partial` includes missing formats, incomplete discovery, PDF coverage that is truncated or unverified, or mixed per-page outcomes. Check pages/links and individual issues. Other states are `no_results`, `unauthorized`, `unsupported`, `timeout`, `budget_exhausted`, `unavailable`, `rate_limited`, `invalid_input`, `disabled`, and `unconfigured`. Cancel the async task to stop waiting and stop submitting new work. Cancellation propagates to the caller.

## Migration and distribution

Existing consumers can keep importing `BrowserExtractor` and `HtmlDocument` from `geowebcollector`. Import the online API from `geowebcollector.acquisition`. Grant acquisition and external processing separately, and check `retain` before storing acquired evidence or content. When passing acquired HTML to `BrowserExtractor`, use the corresponding evidence and purpose. Keep entitlement decisions and business logic in RestaurantTrafficDiagnosis, RestaurantSalesAutomation, GastroPreisRadar, or the consuming application.

Pin version `0.2.0` using the wheel and its SHA-256 recorded beside the build, or pin the full Git SHA recorded in the build manifest.

```text
geowebcollector @ git+https://github.com/augustunbear/GeoWebCollector.git@<full-commit-sha>
```

Build from a clean checkout of that commit using `python -m pip install build` and `python -m build --outdir <release-dir>`. The release manifest records the build command, source commit, package names and SHA-256 checksums. Verify the wheel or source archive against that manifest before installing it with `python -m pip install <wheel>`.

Run the offline Firecrawl Mock suite and Chromium regressions with `GEO_BROWSER_TESTS=1 python -m pytest -q` after installing Chromium. For a live smoke test, confirm the account, spending cap and site authorization, then run one authorized Scrape in the locally bound Playground. Mock coverage validates the adapter contract and guardrails. Deployment acceptance requires separately verified provider configuration and permission.
