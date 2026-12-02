"""Firecrawl v2 adapter with bounded, caller-authorized delegation."""
import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from pydantic import ValidationError

from ..models import Evidence, Issue, Quality, RequestContext, Status
from .contracts import (
    AcquisitionData, AcquisitionJob, AcquisitionResult, Capability, Link, Page, Usage,
)
from .settings import FirecrawlConfig
from .targets import Resolver, system_resolver, target_origin, target_status

_PROVIDER = "firecrawl"
_VERSION = "firecrawl-v2/1"
_MAX_BODY = 4_000_000
_CACHE_ENTRIES = 64
_OPERATIONS = frozenset({
    Capability.scrape, Capability.map, Capability.crawl, Capability.batch,
})
_HTTP_ERRORS = {
    400: Status.invalid_input,
    401: Status.unauthorized,
    402: Status.budget_exhausted,
    403: Status.unauthorized,
    404: Status.unsupported,
    408: Status.timeout,
    410: Status.no_results,
    415: Status.unsupported,
    422: Status.invalid_input,
    429: Status.rate_limited,
    451: Status.unauthorized,
    501: Status.unsupported,
    504: Status.timeout,
}


@dataclass
class _Meter:
    requests: int = 0
    cache_hits: int = 0
    reserved_credits: int = 0
    reported_credits: int = 0
    reported_count: int = 0

    def snapshot(self) -> Usage:
        complete = self.requests > 0 and self.reported_count == self.requests
        return Usage(
            requests=self.requests, cache_hits=self.cache_hits,
            reserved_credits=self.reserved_credits,
            reported_credits=self.reported_credits if complete else None,
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _issue(status: Status, code: str | None = None) -> Issue:
    return Issue(code=code or status.value, message_key=f"acquisition.{code or status.value}")


def _text(value: object, max_chars: int | None = None) -> str | None:
    if isinstance(value, str) and value.strip():
        return value[:max_chars]
    return None


def _retry_delay(value: str | None) -> float | None:
    if value is None:
        return 1.0
    if value.isascii() and value.isdigit() and len(value) < 10:
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
        return max(0.0, (retry_at - _now()).total_seconds()) if retry_at.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


class FirecrawlProvider:
    """One async context and one API budget per provider instance."""

    def __init__(
        self, config: FirecrawlConfig, *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = system_resolver,
    ) -> None:
        self.config = config
        self._resolver = resolver
        self._client = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False,
            timeout=config.timeout_seconds,
        )
        self._slots = asyncio.Semaphore(config.max_concurrency)
        self._pace = asyncio.Lock()
        self._next_request = 0.0
        self._budget_day: date | None = None
        self._used_today = 0
        self._cache: OrderedDict[str, tuple[float, Page]] = OrderedDict()

    async def __aenter__(self) -> "FirecrawlProvider":
        """Enter the provider's HTTP client lifetime."""
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Close the HTTP client and discard cached content."""
        self._cache.clear()
        await self._client.aclose()

    @property
    def capabilities(self) -> frozenset[Capability]:
        """Return implemented operations. Format support varies by deployment."""
        return _OPERATIONS

    async def acquire(
        self, job: AcquisitionJob, context: RequestContext,
    ) -> AcquisitionResult:
        """Check rights and targets, then collect within a single job deadline."""
        meter = _Meter()
        status, origins = self._preflight(job)
        if status != Status.ok:
            return self._result(job, context, meter, status)
        deadline = asyncio.get_running_loop().time() + self.config.timeout_seconds
        root = job.urls[0]
        if job.operation in (Capability.map, Capability.crawl):
            origin, _ = target_origin(root)
            status, links = await self._map(root, job.limit, origins & {origin}, deadline, meter)
            if job.operation == Capability.map or status not in {
                Status.ok, Status.partial, Status.no_results,
            }:
                return self._result(job, context, meter, status, links=links)
            urls = tuple(dict.fromkeys((root, *(link.url for link in links))))[:job.limit]
        else:
            status = Status.ok
            urls = job.urls

        # Preserve input order and deterministic budget priority within a job.
        pages = []
        for url in urls:
            pages.append(await self._scrape(url, job, origins, deadline, meter))
        outcomes = {page.status for page in pages}
        if outcomes == {Status.ok} and status != Status.partial:
            outcome = Status.ok
        elif outcomes & {Status.ok, Status.partial}:
            outcome = Status.partial
        elif len(outcomes) == 1:
            outcome = pages[0].status
        else:
            outcome = Status.partial
        issues = (_issue(Status.partial, "discovery_incomplete"),) if status == Status.partial else ()
        return self._result(job, context, meter, outcome, pages=tuple(pages), issues=issues)

    def _preflight(self, job: AcquisitionJob) -> tuple[Status, set[str]]:
        if self.config.status != Status.ok:
            return self.config.status, set()
        if job.operation not in self.capabilities:
            return Status.unsupported, set()
        rights = job.authorization.rights
        required = ["use", "acquire", "external_process"]
        if job.json_schema is not None:
            required.append("ai_process")
        if not all(rights.allows(action, job.purpose) for action in required):
            return Status.unauthorized, set()
        if job.json_schema is not None and not (self.config.cloud or self.config.self_hosted_json):
            return Status.unsupported, set()
        limits = (len(job.urls), job.limit, job.pdf_max_pages or 1)
        if max(limits) > self.config.max_pages_per_job:
            return Status.invalid_input, set()
        # PDF pages are a job-wide bound, even for batch and crawl.
        count = job.limit if job.operation == Capability.crawl else len(job.urls)
        if job.pdf_max_pages and count * job.pdf_max_pages > self.config.max_pages_per_job:
            return Status.invalid_input, set()
        try:
            origins = {target_origin(value)[0] for value in job.authorization.origins}
            if any(value not in origins for value in job.authorization.origins):
                return Status.invalid_input, set()
            targets = {target_origin(url)[0] for url in job.urls}
        except ValueError:
            return Status.invalid_input, set()
        if not targets <= origins:
            return Status.unauthorized, set()
        return Status.ok, origins

    async def _map(
        self, root: str, limit: int, origins: set[str], deadline: float, meter: _Meter,
    ) -> tuple[Status, tuple[Link, ...]]:
        try:
            async with asyncio.timeout_at(deadline):
                status = await target_status(root, origins, self._resolver)
                if status != Status.ok:
                    return status, ()
                status, payload = await self._call("map", {
                    "url": root, "limit": limit, "includeSubdomains": False,
                    "ignoreQueryParameters": True, "ignoreCache": True,
                }, deadline, meter, credits=1)
                if status != Status.ok:
                    return status, ()
                raw = payload.get("links")
                if not isinstance(raw, list):
                    return Status.unavailable, ()
                links = {}
                filtered = len(raw) > limit
                for item in raw[:limit]:
                    url = item.get("url") if isinstance(item, dict) else None
                    if not isinstance(url, str) or (
                        await target_status(url, origins, self._resolver) != Status.ok
                    ):
                        filtered = True
                        continue
                    links[url] = Link(url=url, title=_text(item.get("title"), 500),
                                      description=_text(item.get("description"), 1000))
                if filtered:
                    return Status.partial, tuple(links.values())
                return (Status.ok if links else Status.no_results), tuple(links.values())
        except TimeoutError:
            return Status.timeout, ()

    async def _scrape(
        self, url: str, job: AcquisitionJob, origins: set[str],
        deadline: float, meter: _Meter,
    ) -> Page:
        try:
            async with asyncio.timeout_at(deadline):
                return await self._fetch_page(url, job, origins, deadline, meter)
        except TimeoutError:
            return self._failure(url, Status.timeout)

    async def _fetch_page(
        self, url: str, job: AcquisitionJob, origins: set[str],
        deadline: float, meter: _Meter,
    ) -> Page:
        # A redirect never inherits permission for a different origin, even for batch jobs.
        origin, _ = target_origin(url)
        origin_scope = origins & {origin}
        status = await target_status(url, origin_scope, self._resolver)
        if status != Status.ok:
            return self._failure(url, status)
        options: dict[str, Any] = {
            "url": url, "formats": ["markdown"], "parsers": [],
            "storeInCache": False, "maxAge": 0, "proxy": "basic",
            "skipTlsVerification": False,
        }
        credits = 1
        if job.include_html:
            options["formats"].append("html")
        if job.json_schema is not None:
            options["formats"].append({"type": "json", "schema": job.json_schema})
            credits += 4
            if self.config.cloud:
                options["checkPromptInjection"] = True
                credits += 4
        if job.pdf_max_pages:
            options["parsers"] = [{"type": "pdf", "mode": "fast", "maxPages": job.pdf_max_pages}]
            credits += job.pdf_max_pages

        cache_key = self._cache_key(job, options)
        if cache_key and cache_key in self._cache:
            expires, cached = self._cache.pop(cache_key)
            if expires > time.monotonic() and (
                await target_status(cached.final_url or url, origin_scope, self._resolver) == Status.ok
            ):
                self._cache[cache_key] = expires, cached
                meter.cache_hits += 1
                return cached

        status, payload = await self._call("scrape", options, deadline, meter, credits)
        if status != Status.ok:
            return self._failure(url, status)
        data = payload.get("data")
        if not isinstance(data, dict):
            return self._failure(url, Status.unavailable)
        metadata = data.get("metadata")
        if not isinstance(metadata, dict):
            return self._failure(url, Status.unavailable, "missing_source_metadata")
        http_status = metadata.get("statusCode")
        if type(http_status) is int and not 200 <= http_status < 300:
            status = Status.no_results if http_status == 404 else _HTTP_ERRORS.get(
                http_status, Status.unavailable,
            )
            return self._failure(url, status)
        final_url = metadata.get("url")
        if not isinstance(final_url, str):
            return self._failure(url, Status.unavailable, "missing_final_url")
        for value in (final_url, metadata.get("sourceURL", url)):
            if not isinstance(value, str) or (
                await target_status(value, origin_scope, self._resolver) != Status.ok
            ):
                return self._failure(url, Status.unauthorized, "unsafe_provider_source")
        page = self._page(url, final_url, job, data, metadata)
        if cache_key and page.status == Status.ok:
            self._cache[cache_key] = time.monotonic() + self.config.cache_ttl, page
            self._cache.move_to_end(cache_key)
            while len(self._cache) > _CACHE_ENTRIES:
                self._cache.popitem(last=False)
        return page

    def _cache_key(self, job: AcquisitionJob, options: dict[str, Any]) -> str | None:
        rights = job.authorization.rights
        if not self.config.cache_ttl or not all(
            rights.allows(action, job.purpose) for action in ("cache", "retain")
        ):
            return None
        key = json.dumps([
            self.config.base_url, job.authorization.model_dump(mode="json"),
            job.purpose, options,
        ], sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(key.encode()).hexdigest()

    @staticmethod
    def _page(
        url: str, final_url: str, job: AcquisitionJob,
        data: dict[str, Any], metadata: dict[str, Any],
    ) -> Page:
        markdown = _text(data.get("markdown"))
        html = _text(data.get("html")) if job.include_html else None
        structured = data.get("json") if job.json_schema is not None else None
        if job.pdf_max_pages and (
            not str(metadata.get("contentType", "")).lower().startswith("application/pdf")
        ):
            return FirecrawlProvider._failure(url, Status.no_results, "source_is_not_pdf")
        if markdown is None and html is None and structured is None:
            return FirecrawlProvider._failure(url, Status.no_results)
        content = json.dumps([markdown, html, structured], sort_keys=True, ensure_ascii=True)
        safe_metadata = {
            key: metadata[key] for key in ("description", "language", "contentType")
            if isinstance(metadata.get(key), str)
        }
        safe_metadata.update({
            key: metadata[key] for key in ("statusCode", "numPages", "totalPages")
            if type(metadata.get(key)) is int
        })
        issues = []
        if markdown is None or (job.include_html and html is None) or (
            job.json_schema is not None and structured is None
        ):
            issues.append(_issue(Status.partial, "missing_format"))
        if job.pdf_max_pages and (
            safe_metadata.get("totalPages", job.pdf_max_pages + 1) > job.pdf_max_pages
        ):
            issues.append(_issue(Status.partial, "pdf_complete_coverage_unverified"))
        if data.get("warning") or metadata.get("error"):
            issues.append(_issue(Status.partial, "provider_warning"))
        try:
            return Page(
                requested_url=url, final_url=final_url,
                title=_text(metadata.get("title"), 500), markdown=markdown, html=html,
                structured_data=structured, metadata=safe_metadata,
                collected_at=_now(), content_hash=hashlib.sha256(content.encode()).hexdigest(),
                status=Status.partial if issues else Status.ok, issues=tuple(issues),
            )
        except ValidationError:
            return FirecrawlProvider._failure(url, Status.unavailable, "invalid_provider_data")

    async def _call(
        self, endpoint: str, options: dict[str, Any], deadline: float,
        meter: _Meter, credits: int,
    ) -> tuple[Status, dict[str, Any]]:
        loop = asyncio.get_running_loop()
        for attempt in range(2):
            try:
                async with self._slots:
                    async with self._pace:
                        # Another in-flight request may extend the shared backoff.
                        while self._next_request > loop.time():
                            await asyncio.sleep(max(0, self._next_request - loop.time()))
                        if loop.time() >= deadline:
                            return Status.timeout, {}
                        budget_day = _now().date()
                        if budget_day != self._budget_day:
                            self._budget_day, self._used_today = budget_day, 0
                        if self._used_today + credits > self.config.daily_budget:
                            return Status.budget_exhausted, {}
                        self._used_today += credits
                        meter.reserved_credits += credits
                        meter.requests += 1
                        self._next_request = loop.time() + 60 / self.config.requests_per_minute
                    status, payload, retry_after = await self._post(
                        endpoint, options, deadline - loop.time(),
                    )
            except httpx.TimeoutException:
                return Status.timeout, {}
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
                return Status.unavailable, {}
            reported = payload.get("creditsUsed")
            if type(reported) is int and reported >= 0:
                meter.reported_count += 1
                meter.reported_credits += reported
            if status == Status.rate_limited and retry_after is not None:
                self._next_request = max(self._next_request, loop.time() + retry_after)
            if attempt or status != Status.rate_limited or retry_after is None:
                return status, payload
            if retry_after >= deadline - loop.time():
                return status, payload
            await asyncio.sleep(retry_after)
        raise AssertionError("bounded retry loop returned no outcome")

    async def _post(
        self, endpoint: str, options: dict[str, Any], remaining: float,
    ) -> tuple[Status, dict[str, Any], float | None]:
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        secret = self.config.api_key
        key = secret.get_secret_value() if secret else None
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = httpx.Request(
            "POST", f"{self.config.base_url}/v2/{endpoint}", headers=headers,
            json={**options, "timeout": max(1000, int(remaining * 1000))},
        )
        response = await self._client.send(request, stream=True)
        try:
            code = response.status_code
            if 300 <= code < 400:
                return Status.unauthorized, {}, None
            if not 200 <= code < 300:
                retry = _retry_delay(response.headers.get("Retry-After")) if code == 429 else None
                return _HTTP_ERRORS.get(code, Status.unavailable), {}, retry
            if response.headers.get("Content-Encoding", "identity") != "identity":
                return Status.unavailable, {}, None
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > _MAX_BODY:
                    return Status.unavailable, {}, None
                body.extend(chunk)
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get("success") is not True:
                return Status.unavailable, {}, None
            if key and key in json.dumps(payload, ensure_ascii=False):
                return Status.unavailable, {}, None
            return Status.ok, payload, None
        finally:
            await response.aclose()

    @staticmethod
    def _failure(url: str, status: Status, code: str | None = None) -> Page:
        return Page(requested_url=url, status=status, issues=(_issue(status, code),))

    @staticmethod
    def _result(
        job: AcquisitionJob, context: RequestContext, meter: _Meter, status: Status,
        *, pages: tuple[Page, ...] = (), links: tuple[Link, ...] = (),
        issues: tuple[Issue, ...] = (),
    ) -> AcquisitionResult:
        collected_at = _now() if links else None
        sources = [
            (page.final_url, page.collected_at, page.content_hash, page.status)
            for page in pages if page.final_url and page.collected_at
        ]
        if links:
            source_url = job.urls[0]
            discovery_hash = hashlib.sha256(
                json.dumps([link.model_dump() for link in links], sort_keys=True).encode(),
            ).hexdigest()
            sources.append((source_url, collected_at, discovery_hash, status))
        evidence = tuple(
            Evidence(
                id=hashlib.sha256(f"{url}:{digest}".encode()).hexdigest(),
                source_id=_PROVIDER, source_type="web", source_ref=url,
                retrieved_at=when, method_version=_VERSION,
                rights=job.authorization.rights,
                quality=Quality(verification="unverified", coverage=coverage.value),
            )
            for url, when, digest, coverage in sources
        )
        return AcquisitionResult(
            context=context, status=status, evidence=evidence,
            issues=issues or (() if status == Status.ok else (_issue(status),)),
            data=AcquisitionData(
                provider=_PROVIDER, operation=job.operation, requested_urls=job.urls,
                purpose=job.purpose, collected_at=max((item[1] for item in sources), default=None),
                pages=pages, links=links, usage=meter.snapshot(),
            ),
        )
