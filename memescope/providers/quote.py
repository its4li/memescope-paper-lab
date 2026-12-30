from __future__ import annotations

import hashlib
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import httpx

from memescope.config import QuoteConfig, _validate_https_base_url
from memescope.models import ensure_utc, to_iso, utcnow

QUOTE_PROVIDER_LABEL = "readonly_quote_v2"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_DECIMALS = 6
MAX_QUOTE_FEE_BPS = 10_000
_RPC_USER_AGENT = "MemeScopePaperLab/0.2 (read-only; paper-mode order quote)"
_HTTPX_LOGGER = logging.getLogger("httpx")


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _raw_amount(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 0 <= value <= MAX_QUOTE_FEE_BPS else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value == int(value):
        parsed = int(value)
        return parsed if parsed <= MAX_QUOTE_FEE_BPS else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed <= MAX_QUOTE_FEE_BPS else None
    return None


def _optional_nonnegative_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _optional_text(value: Any, *, max_length: int = 120) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > max_length or any(ord(char) < 0x20 for char in text):
        return None
    return text


@dataclass(frozen=True)
class QuoteFetchResult:
    """Quote response; observed_at is a client-side observation clock, not source time."""

    ok: bool
    status: str
    reason: str | None = None
    provider: str = QUOTE_PROVIDER_LABEL
    input_mint: str | None = None
    output_mint: str | None = None
    in_amount_raw: int | None = None
    out_amount_raw: int | None = None
    fee_bps: int | None = None
    price_impact_pct: float | None = None
    router: str | None = None
    quote_id: str | None = None
    observed_at: datetime | None = None
    raw_hash: str | None = None
    fee_mint: str | None = None
    platform_fee_amount_raw: int | None = None
    platform_fee_bps: int | None = None
    platform_fee_mint: str | None = None
    signature_fee_lamports: int | None = None
    signature_fee_payer: str | None = None
    prioritization_fee_lamports: int | None = None
    prioritization_fee_payer: str | None = None
    rent_fee_lamports: int | None = None
    rent_fee_payer: str | None = None
    gasless: bool | None = None

    def _network_costs(self) -> dict[str, Any]:
        components = {
            "signature_fee_lamports": self.signature_fee_lamports,
            "prioritization_fee_lamports": self.prioritization_fee_lamports,
            "rent_fee_lamports": self.rent_fee_lamports,
        }
        reported = [value for value in components.values() if value is not None]
        if not reported:
            coverage = "NOT_REPORTED"
        elif len(reported) < len(components):
            coverage = "PARTIAL_REPORT"
        else:
            coverage = "ALL_COMPONENTS_REPORTED"
        return {
            "unit": "lamports",
            "components": components,
            "reported_components_sum_lamports": sum(reported) if reported else None,
            "coverage": coverage,
            "usd_value": None,
            "usd_value_status": "UNPRICED_NO_SOL_USD_CONVERSION",
            "payer_attribution_status": "QUOTE_ONLY_NO_EXECUTED_SETTLEMENT",
            "note": (
                "These are quote-reported estimates, not paid fees. Lamports are not converted "
                "to USD and are not included in paper cash or PnL."
            ),
        }

    def serializable(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "status": self.status,
            "reason": self.reason,
            "input_mint": self.input_mint,
            "output_mint": self.output_mint,
            "in_amount_raw": self.in_amount_raw,
            "out_amount_raw": self.out_amount_raw,
            "fee_bps": self.fee_bps,
            "fee_mint": self.fee_mint,
            "fee_mint_status": "REPORTED" if self.fee_mint else "NOT_REPORTED",
            "platform_fee_amount_raw": self.platform_fee_amount_raw,
            "platform_fee_bps": self.platform_fee_bps,
            "platform_fee_mint": self.platform_fee_mint,
            "price_impact_pct": self.price_impact_pct,
            "signature_fee_lamports": self.signature_fee_lamports,
            "signature_fee_payer": self.signature_fee_payer,
            "prioritization_fee_lamports": self.prioritization_fee_lamports,
            "prioritization_fee_payer": self.prioritization_fee_payer,
            "rent_fee_lamports": self.rent_fee_lamports,
            "rent_fee_payer": self.rent_fee_payer,
            "gasless": self.gasless,
            "network_costs": self._network_costs(),
            "router": self.router,
            "quote_id": self.quote_id,
            "observed_at": to_iso(self.observed_at) if self.observed_at else None,
            "raw_hash": self.raw_hash,
            "execution_status": "QUOTE_ONLY_NOT_EXECUTED",
            "note": (
                "Read-only order quote for simulated paper sizing; not an executed trade "
                "and not a guaranteed fill."
            ),
        }


def _get_without_url_logging(
    client: httpx.Client, url: str, params: dict[str, Any]
) -> httpx.Response:
    loggers = (_HTTPX_LOGGER, logging.getLogger("httpcore"))
    previous_levels: list[tuple[logging.Logger, int]] = []
    for logger in loggers:
        previous = logger.level
        if previous == logging.NOTSET or previous <= logging.INFO:
            logger.setLevel(logging.WARNING)
            previous_levels.append((logger, previous))
    try:
        return client.get(url, params=params)
    finally:
        for logger, previous in previous_levels:
            logger.setLevel(previous)


class ReadOnlyQuoteProvider:
    """Optional keyless read-only quote source for paper sizing (single GET, no retries).

    The current response contract has no source timestamp, so observed_at records
    only the caller's local observation clock and cannot prove upstream data age.
    """

    name = QUOTE_PROVIDER_LABEL
    synthetic = False

    def __init__(
        self,
        config: QuoteConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        time_fn: Callable[[], float] | None = None,
    ):
        self.config = config
        self._base_url = _validate_https_base_url(config.base_url)
        self.endpoint = QUOTE_PROVIDER_LABEL
        self.timeout_seconds = float(config.timeout_seconds)
        self.max_requests_per_minute = int(config.max_requests_per_minute)
        self.min_interval_seconds = float(config.min_interval_seconds)
        self._transport = transport
        self._sleep_fn = sleep_fn or time.sleep
        self._time_fn = time_fn or time.monotonic
        self._request_times: list[float] = []
        self._last_request_at: float | None = None

    def __repr__(self) -> str:
        return f"ReadOnlyQuoteProvider(provider={QUOTE_PROVIDER_LABEL!r})"

    def _begin_request(self) -> str | None:
        now = float(self._time_fn())
        window = [stamp for stamp in self._request_times if now - stamp < 60.0]
        if len(window) >= self.max_requests_per_minute:
            self._request_times = window
            return "QUOTE_LOCAL_RATE_LIMIT"
        if self._last_request_at is not None:
            wait = self.min_interval_seconds - (now - self._last_request_at)
            if wait > 0:
                self._sleep_fn(wait)
                now = float(self._time_fn())
                window = [stamp for stamp in self._request_times if now - stamp < 60.0]
                if len(window) >= self.max_requests_per_minute:
                    self._request_times = window
                    return "QUOTE_LOCAL_RATE_LIMIT"
        self._request_times = window + [now]
        self._last_request_at = now
        return None

    def get_quote(
        self,
        input_mint: str,
        output_mint: str,
        amount_raw: int,
        now: datetime,
    ) -> QuoteFetchResult:
        observed_at = ensure_utc(now or utcnow())
        in_mint = str(input_mint or "").strip()
        out_mint = str(output_mint or "").strip()
        base = {
            "provider": QUOTE_PROVIDER_LABEL,
            "input_mint": in_mint or None,
            "output_mint": out_mint or None,
            "in_amount_raw": amount_raw if isinstance(amount_raw, int) and not isinstance(amount_raw, bool) else None,
            "observed_at": observed_at,
        }
        if not in_mint or not out_mint:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_INVALID_MINT", **base)
        if isinstance(amount_raw, bool) or not isinstance(amount_raw, int) or amount_raw <= 0:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_INVALID_AMOUNT", **base)
        local_limit = self._begin_request()
        if local_limit is not None:
            return QuoteFetchResult(False, "QUOTE_ERROR", local_limit, **base)
        params = {
            "inputMint": in_mint,
            "outputMint": out_mint,
            "amount": str(amount_raw),
        }
        headers = {
            "Accept": "application/json",
            "User-Agent": _RPC_USER_AGENT,
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_seconds),
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        url = f"{self._base_url}/order"
        try:
            with httpx.Client(**client_kwargs) as client:
                response = _get_without_url_logging(client, url, params)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            return QuoteFetchResult(
                False, "QUOTE_ERROR", f"QUOTE_NETWORK_ERROR:{type(exc).__name__}", **base
            )
        except Exception as exc:
            return QuoteFetchResult(
                False, "QUOTE_ERROR", f"QUOTE_CLIENT_ERROR:{type(exc).__name__}", **base
            )
        status = response.status_code
        if status != 200:
            return QuoteFetchResult(
                False, "QUOTE_ERROR", f"QUOTE_HTTP_{status}", **base
            )
        body_text = response.text
        raw_hash = hashlib.sha256(body_text.encode("utf-8")).hexdigest()
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_MALFORMED_JSON", raw_hash=raw_hash, **base)
        if not isinstance(payload, dict):
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_MALFORMED_RESPONSE", raw_hash=raw_hash, **base)
        if payload.get("inputMint") != in_mint or payload.get("outputMint") != out_mint:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_MINT_MISMATCH", raw_hash=raw_hash, **base)
        in_raw = _raw_amount(payload.get("inAmount"))
        out_raw = _raw_amount(payload.get("outAmount"))
        if in_raw is None or out_raw is None:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_INVALID_AMOUNT", raw_hash=raw_hash, **base)
        if in_raw != amount_raw:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_IN_AMOUNT_MISMATCH", raw_hash=raw_hash, **base)
        if out_raw <= 0:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_INVALID_OUT_AMOUNT", raw_hash=raw_hash, **base)
        fee_bps = _optional_int(payload.get("feeBps"))
        if payload.get("feeBps") is not None and fee_bps is None:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_INVALID_FEE_BPS", raw_hash=raw_hash, **base)
        fee_mint = _optional_text(payload.get("feeMint"), max_length=64)
        if payload.get("feeMint") is not None and fee_mint is None:
            return QuoteFetchResult(False, "QUOTE_ERROR", "QUOTE_INVALID_FEE_MINT", raw_hash=raw_hash, **base)
        platform_fee_raw = payload.get("platformFee")
        if platform_fee_raw is not None and not isinstance(platform_fee_raw, dict):
            return QuoteFetchResult(
                False, "QUOTE_ERROR", "QUOTE_INVALID_PLATFORM_FEE", raw_hash=raw_hash, **base
            )
        platform_fee_raw = platform_fee_raw or {}
        platform_fee_amount = _optional_nonnegative_int(platform_fee_raw.get("amount"))
        platform_fee_bps = _optional_int(platform_fee_raw.get("feeBps"))
        platform_fee_mint = _optional_text(platform_fee_raw.get("feeMint"), max_length=64)
        if (
            (platform_fee_raw.get("amount") is not None and platform_fee_amount is None)
            or (platform_fee_raw.get("feeBps") is not None and platform_fee_bps is None)
            or (platform_fee_raw.get("feeMint") is not None and platform_fee_mint is None)
        ):
            return QuoteFetchResult(
                False, "QUOTE_ERROR", "QUOTE_INVALID_PLATFORM_FEE", raw_hash=raw_hash, **base
            )

        network_values: dict[str, int | None] = {}
        for payload_key, result_key in (
            ("signatureFeeLamports", "signature_fee_lamports"),
            ("prioritizationFeeLamports", "prioritization_fee_lamports"),
            ("rentFeeLamports", "rent_fee_lamports"),
        ):
            raw_value = payload.get(payload_key)
            parsed_value = _optional_nonnegative_int(raw_value)
            if raw_value is not None and parsed_value is None:
                return QuoteFetchResult(
                    False, "QUOTE_ERROR", "QUOTE_INVALID_NETWORK_FEE", raw_hash=raw_hash, **base
                )
            network_values[result_key] = parsed_value

        payer_values: dict[str, str | None] = {}
        for payload_key, result_key in (
            ("signatureFeePayer", "signature_fee_payer"),
            ("prioritizationFeePayer", "prioritization_fee_payer"),
            ("rentFeePayer", "rent_fee_payer"),
        ):
            raw_value = payload.get(payload_key)
            parsed_value = _optional_text(raw_value, max_length=64)
            if raw_value is not None and parsed_value is None:
                return QuoteFetchResult(
                    False, "QUOTE_ERROR", "QUOTE_INVALID_NETWORK_FEE_PAYER", raw_hash=raw_hash, **base
                )
            payer_values[result_key] = parsed_value
        gasless = payload.get("gasless")
        if gasless is not None and not isinstance(gasless, bool):
            return QuoteFetchResult(
                False, "QUOTE_ERROR", "QUOTE_INVALID_GASLESS_FLAG", raw_hash=raw_hash, **base
            )

        price_impact_pct: float | None = None
        if payload.get("priceImpact") is not None:
            price_impact_pct = _safe_float(payload.get("priceImpact"))
            if price_impact_pct is None:
                return QuoteFetchResult(
                    False, "QUOTE_ERROR", "QUOTE_INVALID_PRICE_IMPACT", raw_hash=raw_hash, **base
                )
        elif payload.get("priceImpactPct") is not None:
            ratio = _safe_float(payload.get("priceImpactPct"))
            if ratio is None:
                return QuoteFetchResult(
                    False, "QUOTE_ERROR", "QUOTE_INVALID_PRICE_IMPACT", raw_hash=raw_hash, **base
                )
            price_impact_pct = ratio * 100.0
        router = payload.get("router") if isinstance(payload.get("router"), str) else None
        quote_id_raw = payload.get("requestId")
        if not isinstance(quote_id_raw, str) or not quote_id_raw.strip():
            quote_id_raw = payload.get("quoteId")
        quote_id = (
            quote_id_raw.strip()[:120]
            if isinstance(quote_id_raw, str) and quote_id_raw.strip()
            else None
        )
        return QuoteFetchResult(
            ok=True,
            status="QUOTED",
            reason=None,
            provider=QUOTE_PROVIDER_LABEL,
            input_mint=in_mint,
            output_mint=out_mint,
            in_amount_raw=in_raw,
            out_amount_raw=out_raw,
            fee_bps=fee_bps,
            fee_mint=fee_mint,
            platform_fee_amount_raw=platform_fee_amount,
            platform_fee_bps=platform_fee_bps,
            platform_fee_mint=platform_fee_mint,
            price_impact_pct=price_impact_pct,
            **network_values,
            **payer_values,
            gasless=gasless,
            router=router[:30] if router else None,
            quote_id=quote_id,
            observed_at=observed_at,
            raw_hash=raw_hash,
        )
