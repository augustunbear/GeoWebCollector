"""Online, rights-gated web acquisition contracts and providers."""
from .contracts import (
    AcquisitionData as AcquisitionData,
    AcquisitionJob as AcquisitionJob,
    AcquisitionResult as AcquisitionResult,
    Authorization as Authorization,
    Capability as Capability,
    Link as Link,
    Page as Page,
    Usage as Usage,
    WebAcquisitionProvider as WebAcquisitionProvider,
)
from .firecrawl import FirecrawlProvider as FirecrawlProvider
from .settings import FirecrawlConfig as FirecrawlConfig
