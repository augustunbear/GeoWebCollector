"""Provider-independent data contracts for online acquisition."""
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from pydantic import Field, model_validator

from ..models import FrozenModel, Issue, RequestContext, Result, Rights, Status


# FrozenModel represents JSON arrays as tuples in memory and JSON lists on the wire.
type JsonValue = dict[str, JsonValue] | tuple[JsonValue, ...] | str | bool | int | float | None


class Capability(StrEnum):
    """Operations exposed by the provider interface."""

    scrape = "scrape"
    map = "map"
    crawl = "crawl"
    batch = "batch"
    search = "search"
    monitor = "monitor"


class Authorization(FrozenModel):
    """Trusted caller grant for a tenant, exact origins, and a single purpose."""

    tenant_id: str = Field(min_length=1, max_length=128)
    origins: tuple[str, ...] = Field(min_length=1, max_length=100)
    rights: Rights


class AcquisitionJob(FrozenModel):
    """A bounded acquisition request carrying a caller-issued authorization."""

    operation: Capability
    urls: tuple[str, ...] = Field(min_length=1, max_length=100)
    purpose: str = Field(min_length=1, max_length=128)
    authorization: Authorization
    limit: int = Field(default=1, ge=1, le=100)
    include_html: bool = False
    json_schema: dict[str, JsonValue] | None = None
    pdf_max_pages: int | None = Field(default=None, ge=1, le=100)

    @model_validator(mode="after")
    def check_shape(self) -> "AcquisitionJob":
        """Reject conflicting format options and ambiguous multiple targets."""
        if self.operation != Capability.batch and len(self.urls) != 1:
            raise ValueError("this operation requires exactly one URL")
        if self.operation == Capability.map and (
            self.include_html or self.json_schema is not None or self.pdf_max_pages
        ):
            raise ValueError("map provides links only")
        if self.pdf_max_pages and (self.include_html or self.json_schema is not None):
            raise ValueError("PDF text cannot be combined with HTML or structured JSON")
        return self


class Page(FrozenModel):
    """Untrusted page content and a per-target outcome."""

    requested_url: str
    final_url: str | None = None
    title: str | None = None
    markdown: str | None = None
    html: str | None = None
    structured_data: JsonValue = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    collected_at: datetime | None = None
    content_hash: str | None = None
    status: Status
    issues: tuple[Issue, ...] = ()


class Link(FrozenModel):
    """A discovered and in-scope URL."""

    url: str
    title: str | None = None
    description: str | None = None


class Usage(FrozenModel):
    """API attempts, local cache hits, and provider-specific credit units."""

    requests: int = 0
    cache_hits: int = 0
    reserved_credits: int = 0
    reported_credits: int | None = None


class AcquisitionData(FrozenModel):
    """Payload shared by all acquisition operations."""

    provider: str
    operation: Capability
    requested_urls: tuple[str, ...]
    purpose: str
    collected_at: datetime | None = None
    pages: tuple[Page, ...] = ()
    links: tuple[Link, ...] = ()
    usage: Usage


AcquisitionResult = Result[AcquisitionData]


class WebAcquisitionProvider(Protocol):
    """Async provider interface for caller-authorized acquisition."""

    @property
    def capabilities(self) -> frozenset[Capability]:
        """Return operations supported by this adapter and deployment."""

    async def acquire(
        self, job: AcquisitionJob, context: RequestContext,
    ) -> AcquisitionResult:
        """Run a bounded job and return normalized data, provenance, and usage."""
