"""Local-only Firecrawl Playground adapter, separate from offline extraction."""
import asyncio
import json
import threading
import time
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from .acquisition import AcquisitionJob, Authorization, Capability, FirecrawlConfig, FirecrawlProvider
from .acquisition.targets import Resolver, system_resolver, target_origin
from .models import Permission, RequestContext, Rights, Status


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Capability
    urls: list[str] = Field(min_length=1, max_length=100)
    purpose: str = Field(min_length=1, max_length=128)
    authorized: StrictBool
    include_html: StrictBool = False
    structured_json: StrictBool = False
    ai_authorized: StrictBool = False
    limit: int = Field(default=1, ge=1, le=100, strict=True)
    pdf_max_pages: int | None = Field(default=None, ge=1, le=100, strict=True)


class FirecrawlPlayground:
    """Keep local usage limits across requests while serializing online jobs."""

    def __init__(
        self, config: FirecrawlConfig | None, *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = system_resolver,
    ) -> None:
        self.config = config
        self._transport = transport
        self._resolver = resolver
        self._lock = threading.Lock()
        self._runner = asyncio.Runner()
        self._provider: FirecrawlProvider | None = None

    @classmethod
    def from_env(cls) -> "FirecrawlPlayground":
        """Load configuration without exposing invalid values or credentials."""
        try:
            config = FirecrawlConfig.from_env()
        except (ValidationError, ValueError):
            return cls(None)
        return cls(config.model_copy(update={"timeout_seconds": min(config.timeout_seconds, 30)}))

    def readiness(self) -> dict[str, object]:
        """Report safe configuration status without contacting the provider."""
        config = self.config
        if config is None:
            return {"status": Status.unconfigured}
        status = config.status
        if status == Status.ok and config.daily_budget == 0:
            status = Status.budget_exhausted
        return {
            "status": status, "deployment": "cloud" if config.cloud else "self-hosted",
            "structured_json": config.cloud or config.self_hosted_json,
            "max_pages_per_job": config.max_pages_per_job,
        }

    def run(self, raw: bytes) -> tuple[int, dict[str, object]]:
        """Validate explicit local consent before starting any acquisition."""
        started = time.monotonic()
        try:
            params = _Input.model_validate_json(raw)
            if not params.authorized or (params.structured_json and not params.ai_authorized):
                return 403, {"status": Status.unauthorized}
            origins = tuple(sorted({target_origin(url)[0] for url in params.urls}))
            schema = {
                "type": "object", "properties": {"title": {"type": "string"}},
                "required": ["title"], "additionalProperties": False,
            } if params.structured_json else None
            job = AcquisitionJob(
                urls=tuple(params.urls), operation=params.operation, purpose=params.purpose,
                authorization=Authorization(
                    tenant_id="local-playground", origins=origins,
                    rights=Rights(
                        acquire=Permission.allowed, use=Permission.allowed,
                        display=Permission.allowed, external_process=Permission.allowed,
                        ai_process=Permission.allowed if params.ai_authorized else Permission.unknown,
                        permitted_purpose=params.purpose,
                    ),
                ),
                limit=params.limit, include_html=params.include_html, json_schema=schema,
                pdf_max_pages=params.pdf_max_pages,
            )
        except (ValueError, ValidationError):
            return 400, {"status": Status.invalid_input}
        readiness = self.readiness()["status"]
        if readiness != Status.ok:
            return 409, {"status": readiness}
        if not self._lock.acquire(blocking=False):
            return 429, {"status": Status.rate_limited}
        try:
            result = self._runner.run(self._acquire(job))
            return 200, {
                "result": result,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
        except (RuntimeError, ValueError):
            return 503, {"status": Status.unavailable}
        finally:
            self._lock.release()

    async def _acquire(self, job: AcquisitionJob) -> dict[str, object]:
        if self._provider is None:
            assert self.config is not None
            self._provider = FirecrawlProvider(
                self.config, transport=self._transport, resolver=self._resolver,
            )
            await self._provider.__aenter__()
        context = RequestContext(request_id=uuid4().hex)
        return (await self._provider.acquire(job, context)).model_dump(mode="json")

    def close(self) -> None:
        """Release the online HTTP client and its dedicated event loop."""
        with self._lock:
            if self._provider:
                self._runner.run(self._provider.__aexit__(None, None, None))
            self._runner.close()


def response_json(value: dict[str, object]) -> bytes:
    """Serialize a response as UTF-8 data, never as executable markup."""
    return json.dumps(value, ensure_ascii=True).encode("utf-8")
