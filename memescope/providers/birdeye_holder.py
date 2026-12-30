from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from pydantic import SecretStr

from memescope.models import SOLANA_ADDRESS_RE, ensure_utc

BIRDEYE_HOLDER_LABEL = "birdeye_holder_wallet"
BIRDEYE_HOLDER_ENDPOINT = "/defi/v3/token/holder"
BIRDEYE_HOLDER_URL = "https://public-api.birdeye.so/defi/v3/token/holder"
BIRDEYE_HOLDER_COST_CU = 30
BIRDEYE_HOLDER_MAX_STANDARD_CU = 30_000
BIRDEYE_HOLDER_MAX_RPS = 1


def _secret_value(value: str | SecretStr | None) -> str | None:
    if isinstance(value, SecretStr):
        return value.get_secret_value().strip() or None
    if isinstance(value, str):
        return value.strip() or None
    return None


def _percentage(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 100.0:
        return None
    return number


@dataclass(frozen=True)
class HolderConcentrationResult:
    ok: bool
    value_pct: float | None
    reason: str
    observed_at: datetime
    raw_hash: str | None = None
    endpoint: str = BIRDEYE_HOLDER_ENDPOINT
    query: str | None = None
    provider: str = BIRDEYE_HOLDER_LABEL


class BirdeyeHolderReadOnlyProvider:
    """One-shot, read-only wallet-level top-holder concentration fetch.

    The API key is used only in the X-API-KEY header, never in a URL, error,
    repr, persisted response body, or provider provenance. This class does not
    retry; request-count and CU budgets are enforced by the scanner.
    """

    name = BIRDEYE_HOLDER_LABEL
    synthetic = False

    def __init__(
        self,
        api_key: str | SecretStr | None,
        *,
        timeout_seconds: float = 8.0,
        transport: httpx.BaseTransport | None = None,
    ):
        key = _secret_value(api_key)
        if not key:
            raise ValueError("Birdeye Holder requires an API key from the environment")
        self._api_key = key
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport

    def __repr__(self) -> str:
        return "BirdeyeHolderReadOnlyProvider(api_key=<redacted>)"

    def get_top10_wallet_concentration(
        self, token_address: str, now: datetime
    ) -> HolderConcentrationResult:
        observed_at = ensure_utc(now)
        address = str(token_address or "").strip()
        query = f"address={address};mode=wallet;limit=10;offset=0;ui_amount_mode=scaled"
        if not SOLANA_ADDRESS_RE.fullmatch(address):
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_INVALID_TOKEN_ADDRESS", observed_at,
                query=None,
            )
        headers = {
            "Accept": "application/json",
            "X-API-KEY": self._api_key,
            "x-chain": "solana",
            "User-Agent": "MemeScopePaperLab/0.2 (read-only; paper-mode holder evidence)",
        }
        params = {
            "address": address,
            "mode": "wallet",
            "limit": 10,
            "offset": 0,
            "ui_amount_mode": "scaled",
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_seconds),
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        try:
            with httpx.Client(**client_kwargs) as client:
                response = client.get(BIRDEYE_HOLDER_URL, params=params)
        except httpx.TimeoutException:
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_TIMEOUT", observed_at, query=query
            )
        except httpx.HTTPError:
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_NETWORK_ERROR", observed_at, query=query
            )
        except Exception:
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_CLIENT_ERROR", observed_at, query=query
            )

        raw_hash = hashlib.sha256(response.content).hexdigest()
        if response.status_code != 200:
            return HolderConcentrationResult(
                False, None, f"BIRDEYE_HOLDER_HTTP_{response.status_code}", observed_at,
                raw_hash=raw_hash, query=query,
            )
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_MALFORMED_JSON", observed_at,
                raw_hash=raw_hash, query=query,
            )
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_UNSUCCESSFUL_RESPONSE", observed_at,
                raw_hash=raw_hash, query=query,
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_MISSING_DATA", observed_at,
                raw_hash=raw_hash, query=query,
            )
        raw_pct = data.get("top10_hold_percent")
        if raw_pct is None:
            raw_pct = data.get("top10HoldPercent")
        pct = _percentage(raw_pct)
        if pct is None:
            return HolderConcentrationResult(
                False, None, "BIRDEYE_HOLDER_INVALID_TOP10_PERCENT", observed_at,
                raw_hash=raw_hash, query=query,
            )
        return HolderConcentrationResult(
            True, pct, "BIRDEYE_HOLDER_OBSERVED", observed_at,
            raw_hash=raw_hash, query=query,
        )
