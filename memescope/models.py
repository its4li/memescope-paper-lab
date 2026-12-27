from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SOLANA_ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
EVM_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
ALLOWED_CHAINS = {"solana", "ethereum"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_iso(value: datetime) -> str:
    return ensure_utc(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timestamp must be an ISO-8601 string")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return ensure_utc(parsed)


def validate_chain_address(chain: str, address: str) -> str:
    if chain == "solana" and SOLANA_ADDRESS_RE.fullmatch(address):
        return address
    if chain == "ethereum" and EVM_ADDRESS_RE.fullmatch(address):
        return address
    raise ValueError(f"Invalid {chain} address")


class FieldValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Any
    observed_at: datetime
    source: str = Field(min_length=1, max_length=80)
    synthetic: bool = False
    verified: bool = False
    note: str | None = Field(default=None, max_length=500)
    chain: str | None = None
    token_address: str | None = None
    pair_address: str | None = None
    endpoint: str | None = Field(default=None, max_length=200)
    query: str | None = Field(default=None, max_length=300)
    raw_hash: str | None = Field(default=None, max_length=64)
    source_timestamp: datetime | None = None

    @field_validator("observed_at", "source_timestamp")
    @classmethod
    def normalize_time(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    def serializable(self) -> dict[str, Any]:
        payload = self.model_dump()
        payload["observed_at"] = to_iso(self.observed_at)
        if self.source_timestamp is not None:
            payload["source_timestamp"] = to_iso(self.source_timestamp)
        return payload


class TokenSnapshot(BaseModel):
    """Normalized, provenance-preserving observation of one pair."""

    model_config = ConfigDict(extra="forbid")

    chain: str
    token_address: str
    pair_address: str
    symbol: str
    name: str
    source: str = Field(min_length=1, max_length=80)
    synthetic: bool = False
    observed_at: datetime
    fetched_at: datetime
    fields: dict[str, FieldValue]
    raw: dict[str, Any] = Field(default_factory=dict)

    @field_validator("observed_at", "fetched_at")
    @classmethod
    def normalize_times(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @model_validator(mode="after")
    def validate_snapshot(self) -> "TokenSnapshot":
        if self.chain not in ALLOWED_CHAINS:
            raise ValueError(f"Unsupported chain: {self.chain}")
        validate_chain_address(self.chain, self.token_address)
        validate_chain_address(self.chain, self.pair_address)
        if not self.symbol.strip() or len(self.symbol) > 32:
            raise ValueError("Invalid token symbol")
        if len(self.name) > 120:
            raise ValueError("Token name is too long")
        if len(self.fields) > 64:
            raise ValueError("Too many data fields")
        for key, field in self.fields.items():
            if not re.fullmatch(r"[a-z0-9_]{1,64}", key):
                raise ValueError(f"Invalid field name: {key!r}")
            if field.observed_at > self.fetched_at:
                raise ValueError(f"Field {key!r} observed_at is after snapshot fetched_at")
            if field.chain is not None and field.chain != self.chain:
                raise ValueError(f"Field {key!r} belongs to a different chain")
            if field.token_address is not None and field.token_address != self.token_address:
                raise ValueError(f"Field {key!r} belongs to a different token")
            if field.pair_address is not None and field.pair_address != self.pair_address:
                raise ValueError(f"Field {key!r} belongs to a different pair")
        return self

    @property
    def pair_key(self) -> str:
        return f"{self.chain}:{self.pair_address}"

    def serializable(self) -> dict[str, Any]:
        payload = self.model_dump(exclude={"fields"})
        payload["observed_at"] = to_iso(self.observed_at)
        payload["fetched_at"] = to_iso(self.fetched_at)
        payload["fields"] = {key: value.serializable() for key, value in self.fields.items()}
        return payload

    def field_is_usable(
        self,
        name: str,
        assessed_at: datetime,
        stale_after_seconds: int,
        *,
        expected_chain: str | None = None,
        expected_token_address: str | None = None,
        expected_pair_address: str | None = None,
    ) -> tuple[bool, str | None]:
        field = self.fields.get(name)
        if field is None or field.value is None:
            return False, "MISSING"
        if not field.verified:
            return False, "UNVERIFIED"
        if expected_chain is not None:
            if self.chain != expected_chain or (field.chain is not None and field.chain != expected_chain):
                return False, "CHAIN_MISMATCH"
        if expected_pair_address is not None:
            if self.pair_address != expected_pair_address or (
                field.pair_address is not None and field.pair_address != expected_pair_address
            ):
                return False, "PAIR_MISMATCH"
        if expected_token_address is not None:
            if self.token_address != expected_token_address or (
                field.token_address is not None and field.token_address != expected_token_address
            ):
                return False, "TOKEN_MISMATCH"
        assessed = ensure_utc(assessed_at)
        observed = ensure_utc(field.observed_at)
        if observed > assessed:
            return False, "TIMESTAMP_IN_FUTURE"
        age = (assessed - observed).total_seconds()
        if age > stale_after_seconds:
            return False, "STALE"
        return True, None

    def data_age_seconds(self, assessed_at: datetime) -> int | None:
        times = [ensure_utc(assessed_at) - ensure_utc(f.observed_at) for f in self.fields.values()]
        if not times:
            return None
        return max(0, int(max(times).total_seconds()))


class FactorBreakdown(BaseModel):
    factor: str
    weight: float
    points: float
    status: Literal["PASS", "WARN", "FAIL", "UNKNOWN"]
    observed: list[str] = Field(default_factory=list)
    suspicion: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)

    def serializable(self) -> dict[str, Any]:
        return self.model_dump()


class RiskDecision(BaseModel):
    token_address: str
    pair_address: str
    chain: str
    symbol: str
    score: float
    label: Literal["PAPER_BUY_CANDIDATE", "HOLD_INSUFFICIENT_DATA", "REJECT"]
    reasons: list[str]
    breakdown: list[FactorBreakdown]
    missing_critical: list[str] = Field(default_factory=list)
    assessed_at: datetime
    data_age_seconds: int | None = None
    synthetic: bool = False
    snapshot_id: int | None = None
    rules_version: str = "1.0"

    def serializable(self) -> dict[str, Any]:
        payload = self.model_dump()
        payload["assessed_at"] = to_iso(self.assessed_at)
        return payload


class HistoricalBar(BaseModel):
    """Timestamped synthetic or archived bar used only by the isolated backtester."""

    model_config = ConfigDict(extra="forbid")

    timestamp: datetime
    chain: str
    token_address: str
    pair_address: str
    symbol: str
    open: float = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)
    snapshot: TokenSnapshot
    source: str
    synthetic: bool

    @field_validator("timestamp")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @model_validator(mode="after")
    def validate_bar(self) -> "HistoricalBar":
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("Invalid OHLC bar")
        if self.low > self.high:
            raise ValueError("Bar low cannot exceed high")
        if not self.source.strip():
            raise ValueError("Bar source must be labelled")
        if (
            self.snapshot.chain != self.chain
            or self.snapshot.token_address != self.token_address
            or self.snapshot.pair_address != self.pair_address
        ):
            raise ValueError("Bar identity does not match its snapshot pair")
        if ensure_utc(self.snapshot.fetched_at) > ensure_utc(self.timestamp):
            raise ValueError("Bar snapshot is observed after the bar timestamp")
        return self

    @property
    def pair_key(self) -> str:
        return f"{self.chain}:{self.pair_address}"

