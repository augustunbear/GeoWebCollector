"""Validated Firecrawl deployment settings."""
import ipaddress
import os
import re
from urllib.parse import urlsplit

from pydantic import ConfigDict, Field, SecretStr, field_validator

from ..models import FrozenModel, Status

CLOUD = "https://api.firecrawl.dev"


class FirecrawlConfig(FrozenModel):
    """Configuration loaded from trusted operator settings."""

    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = False
    base_url: str = CLOUD
    api_key: SecretStr | None = None
    timeout_seconds: float = Field(default=15, ge=1, le=120)
    max_pages_per_job: int = Field(default=5, ge=1, le=100)
    max_concurrency: int = Field(default=2, ge=1, le=20)
    requests_per_minute: int = Field(default=10, ge=1, le=60000)
    daily_budget: int = Field(default=0, ge=0)
    cache_ttl: int = Field(default=0, ge=0, le=86400)
    cloud_no_overage: bool = False
    cloud_target_limits_accepted: bool = False
    self_hosted_egress_confirmed: bool = False
    allow_anonymous: bool = False
    self_hosted_json: bool = False

    @field_validator("base_url")
    @classmethod
    def normalize_base(cls, value: str) -> str:
        """Accept only a fixed API origin, with HTTP limited to loopback IPs."""
        if not value.isascii() or any(c.isspace() or ord(c) < 32 or c in "\\?#" for c in value):
            raise ValueError("invalid Firecrawl API origin")
        parts = urlsplit(value)
        hostname = parts.hostname
        if not hostname or parts.username is not None or parts.path.rstrip("/") not in ("", "/v2"):
            raise ValueError("invalid Firecrawl API origin")
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            loopback = False
        if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
            raise ValueError("Firecrawl origin requires HTTPS or an explicit loopback IP")
        if parts.port == 0:
            raise ValueError("invalid Firecrawl API port")
        if hostname.rstrip(".").lower() == "api.firecrawl.dev":
            if parts.scheme != "https" or parts.port not in (None, 443):
                raise ValueError("invalid Firecrawl Cloud origin")
            return CLOUD
        return f"{parts.scheme}://{parts.netloc.lower()}"

    @field_validator("api_key")
    @classmethod
    def normalize_key(cls, key: SecretStr | None) -> SecretStr | None:
        """Accept a single printable bearer credential."""
        if key is None or not key.get_secret_value().strip():
            return None
        value = key.get_secret_value()
        if not re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", value):
            raise ValueError("invalid API key characters")
        return key

    @property
    def cloud(self) -> bool:
        """Identify the official v2 API origin."""
        return self.base_url == CLOUD

    @property
    def status(self) -> Status:
        """Return readiness without a network request or credential disclosure."""
        if not self.enabled:
            return Status.disabled
        if self.cloud:
            if self.api_key and self.cloud_no_overage and self.cloud_target_limits_accepted:
                return Status.ok
            return Status.unconfigured
        if not self.self_hosted_egress_confirmed or not (self.api_key or self.allow_anonymous):
            return Status.unconfigured
        return Status.ok

    @classmethod
    def from_env(cls) -> "FirecrawlConfig":
        """Read FIRECRAWL-prefixed configuration from the process environment."""
        values = {
            field: os.environ[f"FIRECRAWL_{field.upper()}"]
            for field in cls.model_fields if f"FIRECRAWL_{field.upper()}" in os.environ
        }
        return cls(**values)
