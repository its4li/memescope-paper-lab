from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from memescope.models import TokenSnapshot


class ProviderError(RuntimeError):
    """A provider failed without supplying a usable observation."""


@dataclass
class ProviderBatch:
    snapshots: list[TokenSnapshot] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    source: str = "unknown"
    synthetic: bool = False
    requests_used: int | None = None
    # Raw provider responses kept verbatim for reconstruction (no secrets).
    raw_responses: list[dict[str, Any]] = field(default_factory=list)
    # Normalized OHLCV series; each entry carries provenance and observed_at.
    ohlcv_series: list[dict[str, Any]] = field(default_factory=list)
    # Provider-level coverage accounting (reported/overflow/excluded identities). Empty if unsupported.
    coverage: dict[str, Any] = field(default_factory=dict)


class MarketDataProvider(Protocol):
    name: str
    synthetic: bool

    async def fetch(self, chain: str, limit: int, now: datetime) -> ProviderBatch:
        """Return read-only pair observations. Implementations must never trade."""
        ...


class UnavailableProvider:
    """Explicit placeholder for a chain/provider that is not configured."""

    synthetic = False

    def __init__(self, name: str, reason: str):
        self.name = name
        self.reason = reason

    async def fetch(self, chain: str, limit: int, now: datetime) -> ProviderBatch:
        raise ProviderError(self.reason)
