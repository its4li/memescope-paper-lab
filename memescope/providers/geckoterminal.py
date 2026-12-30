from __future__ import annotations

import asyncio
import hashlib
import json
import math
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from memescope.config import GeckoTerminalConfig, _validate_https_base_url
from memescope.models import FieldValue, TokenSnapshot, ensure_utc, parse_iso, to_iso
from memescope.providers.base import ProviderBatch

DOCS_URL = "https://docs.coingecko.com/docs/keyless-public-api"
API_REFERENCE_URL = "https://docs.coingecko.com/demo/reference/latest-pools-network"
POOL_REFERENCE_URL = "https://docs.coingecko.com/demo/reference/pool-address"
OHLCV_REFERENCE_URL = "https://docs.coingecko.com/demo/reference/pool-ohlcv-contract-address"
TERMS_URL = "https://www.coingecko.com/en/api_terms"
TIMEFRAME_SECONDS = {"minute": 60, "hour": 3600, "day": 86400}
MAX_RETRY_AFTER_SECONDS = 10.0
MAX_POOLS_PER_RESPONSE = 500


def _number(value: Any, *, allow_zero: bool = True) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if number < 0 or (not allow_zero and number == 0):
        return None
    return number


def _integer(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0 or number != int(number):
        return None
    return int(number)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _query_string(params: dict[str, Any]) -> str:
    return urlencode([(key, str(value)) for key, value in params.items()])


def _utc_from_unix(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0 or number != int(number):
        return None
    try:
        return datetime.fromtimestamp(int(number), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


class GeckoTerminalReadOnlyProvider:
    """Keyless, read-only GeckoTerminal public API adapter.

    Documented endpoints used:
      * GET /networks/solana/new_pools (first page only; up to 20 pools per page)
      * GET /networks/solana/pools/{pool_address}/ohlcv/{timeframe}

    The discovery feed is limited: it is the first page of pools created in the
    provider's latest window, not complete Solana coverage. OHLCV candles carry
    bucket-start timestamps and may skip empty intervals; they are market marks,
    never guaranteed executable prices. No API key or auth header is sent.
    """

    name = "geckoterminal_keyless"
    synthetic = False

    def __init__(
        self,
        config: GeckoTerminalConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ):
        self.config = config
        self.base_url = _validate_https_base_url(config.base_url)
        self.timeout_seconds = config.timeout_seconds
        self.planned_requests = config.planned_requests_per_fetch
        self.max_requests_per_minute = config.max_requests_per_minute
        self.discovery_limit = config.max_pools_per_page
        self._transport = transport
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._raw_records: list[dict[str, Any]] = []
        self._requests_used = 0
        self._request_limit = self.planned_requests
        self._errors: list[str] = []
        self._coverage: dict[str, Any] = {}
        self._now: datetime | None = None

    # ---- public provider interface --------------------------------------

    async def fetch(self, chain: str, limit: int, now: datetime) -> ProviderBatch:
        self._raw_records = []
        self._requests_used = 0
        self._request_limit = self.planned_requests
        self._errors = []
        self._coverage = {
            "reported_pool_count": 0,
            "reported_pool_ids": [],
            "excluded_pools": [],
            "overflow_count": 0,
        }
        self._now = ensure_utc(now)
        if chain != "solana":
            return ProviderBatch(
                snapshots=[], errors=[f"UNSUPPORTED_CHAIN:{chain}"], source=self.name,
                synthetic=False, requests_used=0, raw_responses=[], ohlcv_series=[],
                coverage=dict(self._coverage),
            )
        if not self.config.enabled:
            return ProviderBatch(
                snapshots=[], errors=["GECKOTERMINAL_DISABLED"], source=self.name,
                synthetic=False, requests_used=0, raw_responses=[], ohlcv_series=[],
                coverage=dict(self._coverage),
            )

        headers = {
            "Accept": "application/json",
            "User-Agent": "MemeScopePaperLab/0.2 (read-only; Powered by CoinGecko / GeckoTerminal)",
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.config.timeout_seconds),
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        snapshots: list[TokenSnapshot] = []
        ohlcv_series: list[dict[str, Any]] = []

        async with httpx.AsyncClient(**client_kwargs) as client:
            endpoint = f"/networks/{chain}/new_pools"
            params = {"page": self.config.page, "include": "base_token,quote_token"}
            payload, raw_ref, raw_hash = await self._request_json(
                client, kind="new_pools", endpoint=endpoint, params=params,
            )
            if payload is not None:
                snapshots = self._map_new_pools(
                    payload, chain=chain, endpoint=endpoint, params=params,
                    raw_ref=raw_ref, raw_hash=raw_hash, limit=limit,
                )
                selectable = sorted(
                    snapshots,
                    key=lambda snap: (
                        -_snapshot_liquidity(snap),
                        snap.pair_address,
                    ),
                )[: self.config.ohlcv_pools_per_scan]
                for snapshot in selectable:
                    series = await self._fetch_ohlcv(client, snapshot)
                    if series is not None:
                        ohlcv_series.append(series)

        return ProviderBatch(
            snapshots=snapshots,
            errors=list(self._errors),
            source=self.name,
            synthetic=False,
            requests_used=self._requests_used,
            raw_responses=list(self._raw_records),
            ohlcv_series=ohlcv_series,
            coverage=dict(self._coverage),
        )

    async def refresh_pools(
        self,
        chain: str,
        pool_addresses: list[str],
        now: datetime,
        *,
        request_budget: int,
    ) -> ProviderBatch:
        """Refresh specific pools through the documented pool-by-address endpoint."""

        self._raw_records = []
        self._requests_used = 0
        self._request_limit = max(0, int(request_budget))
        self._errors = []
        self._now = ensure_utc(now)
        self._coverage = {
            "reported_pool_count": len(pool_addresses),
            "reported_pool_ids": [f"{chain}:{address}" for address in pool_addresses],
            "excluded_pools": [],
            "overflow_count": 0,
        }
        if chain != "solana":
            return ProviderBatch(
                snapshots=[], errors=[f"UNSUPPORTED_CHAIN:{chain}"], source=self.name,
                synthetic=False, requests_used=0, raw_responses=[], ohlcv_series=[],
                coverage=dict(self._coverage),
            )
        if not self.config.enabled:
            return ProviderBatch(
                snapshots=[], errors=["GECKOTERMINAL_DISABLED"], source=self.name,
                synthetic=False, requests_used=0, raw_responses=[], ohlcv_series=[],
                coverage=dict(self._coverage),
            )
        if self._request_limit <= 0:
            self._errors.append("POOL_REFRESH_REQUEST_BUDGET_EXHAUSTED")
            return ProviderBatch(
                snapshots=[], errors=list(self._errors), source=self.name,
                synthetic=False, requests_used=0, raw_responses=[], ohlcv_series=[],
                coverage=dict(self._coverage),
            )

        headers = {
            "Accept": "application/json",
            "User-Agent": "MemeScopePaperLab/0.2 (read-only; Powered by CoinGecko / GeckoTerminal)",
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.config.timeout_seconds),
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        snapshots: list[TokenSnapshot] = []
        seen_addresses: set[str] = set()
        async with httpx.AsyncClient(**client_kwargs) as client:
            for raw_address in pool_addresses:
                if self._requests_used >= self._request_limit:
                    break
                address = str(raw_address).strip()
                if not address or address in seen_addresses:
                    continue
                seen_addresses.add(address)
                endpoint = f"/networks/{chain}/pools/{address}"
                params = {"include": "base_token,quote_token"}
                payload, raw_ref, raw_hash = await self._request_json(
                    client, kind="pool_refresh", endpoint=endpoint, params=params,
                )
                if payload is None:
                    continue
                if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
                    self._errors.append(f"POOL_REFRESH_MALFORMED_DATA:{address}")
                    continue
                included_by_id: dict[str, dict[str, Any]] = {}
                included = payload.get("included")
                if isinstance(included, list):
                    for item in included:
                        if (
                            isinstance(item, dict)
                            and isinstance(item.get("id"), str)
                            and isinstance(item.get("attributes"), dict)
                        ):
                            included_by_id[item["id"]] = item["attributes"]
                query = _query_string(params)
                try:
                    snapshot = self._map_pool(
                        payload["data"],
                        chain=chain,
                        endpoint=endpoint,
                        params=params,
                        query=query,
                        raw_ref=raw_ref,
                        raw_hash=raw_hash,
                        included_by_id=included_by_id,
                        observation_kind="pool_refresh",
                    )
                except ValueError as exc:
                    self._errors.append(f"POOL_REFRESH_SKIPPED:{address}:{exc}")
                    continue
                if snapshot is None or snapshot.pair_address != address:
                    self._errors.append(f"POOL_REFRESH_IDENTITY_MISMATCH:{address}")
                    continue
                snapshots.append(snapshot)
        return ProviderBatch(
            snapshots=snapshots,
            errors=list(self._errors),
            source=self.name,
            synthetic=False,
            requests_used=self._requests_used,
            raw_responses=list(self._raw_records),
            ohlcv_series=[],
            coverage=dict(self._coverage),
        )

    # ---- HTTP with bounded retries and provenance ------------------------

    async def _request_json(
        self,
        client: httpx.AsyncClient,
        *,
        kind: str,
        endpoint: str,
        params: dict[str, Any],
    ) -> tuple[Any | None, str, str]:
        """Return (payload, raw_ref, raw_hash). Never retries more than max_retries."""

        assert self._now is not None
        url = f"{self.base_url}{endpoint}"
        query = _query_string(params)
        attempts = 1 + self.config.max_retries
        last_ref = ""
        last_hash = ""
        for attempt in range(attempts):
            if self._requests_used >= self._request_limit:
                self._errors.append(f"{kind.upper()}_REQUEST_BUDGET_EXHAUSTED")
                return None, last_ref, last_hash
            self._requests_used += 1
            try:
                response = await client.get(url, params=params)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt + 1 < attempts and self._requests_used < self._request_limit:
                    await self._backoff(attempt)
                    continue
                self._errors.append(
                    f"{kind.upper()}_NETWORK_ERROR:{type(exc).__name__}:after_{attempt + 1}_attempts"
                )
                return None, "", ""
            body_text = response.text
            raw_hash = _sha256_text(body_text)
            raw_ref = f"gecko-{uuid.uuid4().hex[:16]}"
            record = {
                "raw_ref": raw_ref,
                "kind": kind,
                "endpoint": endpoint,
                "params": params,
                "query": query,
                "source_url": url,
                "fetched_at": to_iso(self._now),
                "status_code": response.status_code,
                "sha256": raw_hash,
                "body_text": body_text,
                "content_type": response.headers.get("content-type", ""),
                "synthetic": False,
                "error": None,
            }
            last_ref, last_hash = raw_ref, raw_hash

            status = response.status_code
            if status == 200:
                try:
                    payload = response.json()
                except (ValueError, json.JSONDecodeError):
                    record["error"] = "MALFORMED_JSON"
                    self._raw_records.append(record)
                    self._errors.append(f"{kind.upper()}_MALFORMED_JSON")
                    return None, raw_ref, raw_hash
                self._raw_records.append(record)
                return payload, raw_ref, raw_hash

            retryable = status == 429 or 500 <= status < 600
            if retryable and attempt + 1 < attempts and self._requests_used < self._request_limit:
                record["error"] = f"HTTP_{status}_RETRYING"
                self._raw_records.append(record)
                delay = self.config.retry_backoff_seconds * (2 ** attempt)
                if status == 429:
                    retry_after = _retry_after_seconds(response.headers.get("retry-after"))
                    if retry_after is not None:
                        delay = max(delay, min(retry_after, MAX_RETRY_AFTER_SECONDS))
                await self._sleep_delay(delay)
                continue

            record["error"] = f"HTTP_{status}"
            self._raw_records.append(record)
            suffix = f"_AFTER_{attempt + 1}_ATTEMPTS" if retryable else ""
            self._errors.append(f"{kind.upper()}_HTTP_{status}{suffix}")
            return None, last_ref, last_hash
        return None, last_ref, last_hash

    async def _backoff(self, attempt: int) -> None:
        await self._sleep_delay(self.config.retry_backoff_seconds * (2 ** attempt))

    async def _sleep_delay(self, delay: float) -> None:
        if delay > 0:
            await self._sleep_fn(delay)

    # ---- new_pools mapping ------------------------------------------------

    def _map_new_pools(
        self,
        payload: Any,
        *,
        chain: str,
        endpoint: str,
        params: dict[str, Any],
        raw_ref: str,
        raw_hash: str,
        limit: int,
    ) -> list[TokenSnapshot]:
        assert self._now is not None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            self._errors.append("NEW_POOLS_MALFORMED_DATA")
            self._coverage = {
                "reported_pool_count": 0,
                "reported_pool_ids": [],
                "excluded_pools": [],
                "overflow_count": 0,
            }
            return []
        included_by_id: dict[str, dict[str, Any]] = {}
        included = payload.get("included")
        if isinstance(included, list):
            for item in included:
                if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("attributes"), dict):
                    included_by_id[item["id"]] = item["attributes"]
        raw_pools = payload["data"]
        reported_pool_ids = [
            _raw_pool_identity(raw_pool, chain, index)
            for index, raw_pool in enumerate(raw_pools)
        ]
        self._coverage = {
            "reported_pool_count": len(raw_pools),
            "reported_pool_ids": list(reported_pool_ids),
            "excluded_pools": [],
            "overflow_count": 0,
        }
        if not raw_pools:
            self._errors.append("NEW_POOLS_EMPTY")
            return []
        page_limit = max(0, min(int(limit), self.config.max_pools_per_page))
        overflow_count = max(0, len(raw_pools) - page_limit)
        self._coverage["overflow_count"] = overflow_count
        snapshots: list[TokenSnapshot] = []
        seen_keys: set[str] = set()
        query = _query_string(params)
        for index, raw_pool in enumerate(raw_pools):
            if index >= MAX_POOLS_PER_RESPONSE:
                for overflow_index in range(index, len(raw_pools)):
                    self._coverage["excluded_pools"].append(
                        {
                            "pool_id": reported_pool_ids[overflow_index],
                            "reason": "PROVIDER_RESPONSE_POOL_CAP_EXCEEDED",
                        }
                    )
                self._errors.append("NEW_POOLS_RESPONSE_CAP_EXCEEDED")
                break
            try:
                snapshot = self._map_pool(
                    raw_pool, chain=chain, endpoint=endpoint, params=params, query=query,
                    raw_ref=raw_ref, raw_hash=raw_hash, included_by_id=included_by_id,
                )
            except ValueError as exc:
                self._errors.append(f"POOL_SKIPPED:{index}:{exc}")
                self._coverage["excluded_pools"].append(
                    {
                        "pool_id": reported_pool_ids[index],
                        "reason": f"POOL_SKIPPED:{exc}",
                    }
                )
                continue
            if snapshot is None:
                continue
            if snapshot.pair_key in seen_keys:
                self._errors.append(f"DUPLICATE_POOL_SKIPPED:{snapshot.pair_address}")
                self._coverage["excluded_pools"].append(
                    {
                        "pool_id": snapshot.pair_key,
                        "reason": "DUPLICATE_POOL_SKIPPED",
                    }
                )
                continue
            seen_keys.add(snapshot.pair_key)
            snapshots.append(snapshot)
        if overflow_count > 0:
            self._errors.append("NEW_POOLS_TRUNCATED_BY_PAGE_OR_TOKEN_LIMIT")
        return snapshots

    def _map_pool(
        self,
        raw_pool: Any,
        *,
        chain: str,
        endpoint: str,
        params: dict[str, Any],
        query: str,
        raw_ref: str,
        raw_hash: str,
        included_by_id: dict[str, dict[str, Any]],
        observation_kind: str = "new_pools",
    ) -> TokenSnapshot | None:
        assert self._now is not None
        now = self._now
        if not isinstance(raw_pool, dict):
            raise ValueError("pool_not_object")
        attrs = raw_pool.get("attributes")
        relationships = raw_pool.get("relationships")
        if not isinstance(attrs, dict) or not isinstance(relationships, dict):
            raise ValueError("missing_attributes_or_relationships")
        pool_address = attrs.get("address")
        if not isinstance(pool_address, str) or not pool_address.strip():
            raise ValueError("missing_pool_address")
        pool_address = pool_address.strip()

        base_rel = _relationship_id(relationships, "base_token")
        if base_rel is None or not base_rel.startswith(f"{chain}_"):
            raise ValueError("missing_or_foreign_base_token_relationship")
        base_addr = base_rel[len(chain) + 1 :]
        base_meta = included_by_id.get(base_rel)
        if not isinstance(base_meta, dict):
            raise ValueError("missing_included_base_token_metadata")
        included_addr = base_meta.get("address")
        if not isinstance(included_addr, str) or included_addr != base_addr:
            raise ValueError("base_token_identity_mismatch")
        symbol = base_meta.get("symbol")
        name = base_meta.get("name") or symbol
        if not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 32:
            raise ValueError("invalid_base_token_symbol")
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ValueError("invalid_base_token_name")

        quote_rel = _relationship_id(relationships, "quote_token")
        quote_addr: str | None = None
        if quote_rel is not None and quote_rel.startswith(f"{chain}_"):
            quote_addr = quote_rel[len(chain) + 1 :]
        quote_meta = included_by_id.get(quote_rel) if quote_rel else None
        dex_rel = _relationship_id(relationships, "dex")

        fields: dict[str, FieldValue] = {}
        base_decimals: int | None = None
        if "decimals" in base_meta and base_meta.get("decimals") is not None:
            raw_decimals = base_meta.get("decimals")
            if (
                isinstance(raw_decimals, bool)
                or not isinstance(raw_decimals, int)
                or not 0 <= raw_decimals <= 255
            ):
                self._errors.append(f"INVALID_BASE_TOKEN_DECIMALS:{pool_address}")
            else:
                base_decimals = raw_decimals

        def put(
            field_name: str,
            value: Any,
            *,
            source_timestamp: datetime | None = None,
            note: str | None = None,
        ) -> None:
            fields[field_name] = FieldValue(
                value=value,
                observed_at=now,
                source=self.name,
                synthetic=False,
                verified=True,
                chain=chain,
                token_address=base_addr,
                pair_address=pool_address,
                endpoint=endpoint,
                query=query,
                raw_hash=raw_hash,
                source_timestamp=source_timestamp,
                note=(
                    note
                    or (
                        f"GeckoTerminal pool-by-address field; docs: {POOL_REFERENCE_URL}"
                        if observation_kind == "pool_refresh"
                        else f"GeckoTerminal new_pools field; docs: {API_REFERENCE_URL}"
                    )
                ),
            )

        price = _number(attrs.get("base_token_price_usd"), allow_zero=False)
        if price is None:
            self._errors.append(f"INVALID_OR_MISSING_PRICE:{pool_address}")
        else:
            put("price_usd", price)

        liquidity = _number(attrs.get("reserve_in_usd"), allow_zero=True)
        if liquidity is None:
            self._errors.append(f"INVALID_OR_MISSING_LIQUIDITY:{pool_address}")
        else:
            put("liquidity_usd", liquidity)

        volume_usd = attrs.get("volume_usd")
        volume_h24 = _number(volume_usd.get("h24"), allow_zero=True) if isinstance(volume_usd, dict) else None
        if volume_h24 is None:
            self._errors.append(f"INVALID_OR_MISSING_VOLUME_H24:{pool_address}")
        else:
            put("volume_24h_usd", volume_h24)

        txns = attrs.get("transactions")
        h24 = txns.get("h24") if isinstance(txns, dict) else None
        buys = _integer(h24.get("buys")) if isinstance(h24, dict) else None
        sells = _integer(h24.get("sells")) if isinstance(h24, dict) else None
        if buys is None or sells is None:
            self._errors.append(f"INVALID_OR_MISSING_TRANSACTIONS_H24:{pool_address}")
        else:
            put("buys_24h", buys)
            put("sells_24h", sells)
        if isinstance(h24, dict) and "unique_traders" in h24 and h24.get("unique_traders") is not None:
            unique_traders = _integer(h24.get("unique_traders"))
            if unique_traders is None:
                self._errors.append(f"INVALID_UNIQUE_TRADERS_H24:{pool_address}")
            else:
                put(
                    "unique_traders_h24",
                    unique_traders,
                    note=(
                        "GeckoTerminal transactions.h24.unique_traders; a single-pool "
                        "24h trader count, not an address-level unique_wallets count, "
                        "not a cross-pool unique-wallet total, and not proof of wash trading."
                    ),
                )
        if base_decimals is not None:
            put(
                "base_token_decimals",
                base_decimals,
                note=(
                    "Base token decimals supplied by provider token metadata; used for "
                    "paper order quote sizing, not a market metric."
                ),
            )

        created_raw = attrs.get("pool_created_at")
        created_at: datetime | None = None
        if isinstance(created_raw, str):
            try:
                created_at = parse_iso(created_raw)
            except ValueError:
                created_at = None
        if created_at is None:
            self._errors.append(f"INVALID_OR_MISSING_POOL_CREATED_AT:{pool_address}")
        else:
            put(
                "pair_created_at",
                to_iso(created_at),
                source_timestamp=created_at,
                note="Pool creation timestamp supplied by provider; observed locally at fetch time",
            )

        raw = {
            "provider": self.name,
            "documentation": POOL_REFERENCE_URL if observation_kind == "pool_refresh" else API_REFERENCE_URL,
            "observation_kind": observation_kind,
            "chain": chain,
            "pool_id": raw_pool.get("id"),
            "pool_address": pool_address,
            "base_token": {
                "address": base_addr,
                "symbol": symbol.strip(),
                "name": name.strip(),
                "decimals": base_decimals,
            },
            "quote_token": (
                {
                    "address": quote_addr,
                    "symbol": quote_meta.get("symbol") if isinstance(quote_meta, dict) else None,
                    "name": quote_meta.get("name") if isinstance(quote_meta, dict) else None,
                }
                if quote_addr
                else None
            ),
            "dex_id": dex_rel,
            "endpoint": endpoint,
            "query": query,
            "raw_hash": raw_hash,
            "raw_ref": raw_ref,
            "source_created_at": created_at.isoformat() if created_at else None,
            "source_timestamps_supplied": {"pair_created_at": to_iso(created_at)} if created_at else {},
            "note": (
                "Pool-by-address refresh observation from the documented pool endpoint; "
                "fields absent here stay unknown and fail closed."
                if observation_kind == "pool_refresh"
                else "Discovery feed first page only (up to 20 pools, pools created in provider's recent window); "
                "not complete Solana coverage. Fields absent here stay unknown and fail closed."
            ),
        }
        return TokenSnapshot(
            chain=chain,
            token_address=base_addr,
            pair_address=pool_address,
            symbol=symbol.strip(),
            name=name.strip(),
            source=self.name,
            synthetic=False,
            observed_at=now,
            fetched_at=now,
            fields=fields,
            raw=raw,
        )

    # ---- OHLCV mapping -----------------------------------------------------

    async def _fetch_ohlcv(
        self, client: httpx.AsyncClient, snapshot: TokenSnapshot
    ) -> dict[str, Any] | None:
        assert self._now is not None
        now = self._now
        timeframe = self.config.ohlcv_timeframe
        aggregate = self.config.ohlcv_aggregate
        endpoint = f"/networks/{snapshot.chain}/pools/{snapshot.pair_address}/ohlcv/{timeframe}"
        params: dict[str, Any] = {
            "aggregate": aggregate,
            "limit": self.config.ohlcv_limit,
            "currency": "usd",
            "token": "base",
        }
        if self.config.ohlcv_include_empty_intervals:
            params["include_empty_intervals"] = "true"
        payload, raw_ref, raw_hash = await self._request_json(
            client, kind="ohlcv", endpoint=endpoint, params=params,
        )
        if payload is None:
            return None
        if not isinstance(payload, dict):
            self._errors.append(f"OHLCV_MALFORMED_DATA:{snapshot.pair_address}")
            return None
        data = payload.get("data")
        attrs = data.get("attributes") if isinstance(data, dict) else None
        raw_list = attrs.get("ohlcv_list") if isinstance(attrs, dict) else None
        if not isinstance(raw_list, list):
            self._errors.append(f"OHLCV_MALFORMED_DATA:{snapshot.pair_address}")
            return None
        interval_seconds = TIMEFRAME_SECONDS[timeframe] * aggregate
        candles: list[dict[str, Any]] = []
        seen_ts: set[int] = set()
        for index, item in enumerate(raw_list):
            if not isinstance(item, list) or len(item) < 6:
                self._errors.append(f"OHLCV_MALFORMED_CANDLE:{snapshot.pair_address}:{index}")
                continue
            ts = _integer(item[0])
            open_p = _number(item[1], allow_zero=False)
            high_p = _number(item[2], allow_zero=False)
            low_p = _number(item[3], allow_zero=False)
            close_p = _number(item[4], allow_zero=False)
            volume = _number(item[5], allow_zero=True)
            if (
                ts is None or open_p is None or high_p is None or low_p is None
                or close_p is None or volume is None
            ):
                self._errors.append(f"OHLCV_MALFORMED_CANDLE:{snapshot.pair_address}:{index}")
                continue
            if high_p < max(open_p, close_p) or low_p > min(open_p, close_p) or low_p > high_p:
                self._errors.append(f"OHLCV_INVALID_RANGE:{snapshot.pair_address}:{index}")
                continue
            candle_at = _utc_from_unix(ts)
            if candle_at is None or candle_at > now:
                self._errors.append(f"OHLCV_FUTURE_OR_INVALID_TIMESTAMP:{snapshot.pair_address}:{index}")
                continue
            if ts in seen_ts:
                self._errors.append(f"OHLCV_DUPLICATE_CANDLE_SKIPPED:{snapshot.pair_address}:{ts}")
                continue
            seen_ts.add(ts)
            candles.append(
                {
                    "candle_at": to_iso(candle_at),
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": close_p,
                    "volume": volume,
                    "interval_seconds": interval_seconds,
                }
            )
        if not candles:
            self._errors.append(f"OHLCV_NO_VALID_CANDLES:{snapshot.pair_address}")
            return None
        candles.sort(key=lambda candle: candle["candle_at"])
        query = _query_string(params)
        return {
            "provider": self.name,
            "chain": snapshot.chain,
            "pool_address": snapshot.pair_address,
            "token_address": snapshot.token_address,
            "timeframe": timeframe,
            "aggregate": aggregate,
            "interval_seconds": interval_seconds,
            "currency": "usd",
            "token_side": "base",
            "endpoint": endpoint,
            "query": query,
            "raw_hash": raw_hash,
            "raw_ref": raw_ref,
            "observed_at": to_iso(now),
            "synthetic": False,
            "candles": candles,
            "response_meta": payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
            "note": (
                "OHLCV bucket timestamps are candle starts; intervals without swaps may be skipped unless "
                "include_empty_intervals=true. Candles are market marks, not guaranteed executable prices."
            ),
        }


def _raw_pool_identity(raw_pool: Any, chain: str, index: int) -> str:
    if isinstance(raw_pool, dict):
        attrs = raw_pool.get("attributes")
        if isinstance(attrs, dict):
            address = attrs.get("address")
            if isinstance(address, str) and address.strip():
                return f"{chain}:{address.strip()}"
    return f"{chain}:provider_index:{index}"


def _relationship_id(relationships: dict[str, Any], name: str) -> str | None:
    rel = relationships.get(name)
    if not isinstance(rel, dict):
        return None
    data = rel.get("data")
    if not isinstance(data, dict):
        return None
    value = data.get("id")
    return value if isinstance(value, str) else None


def _retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        number = float(value.strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _snapshot_liquidity(snapshot: TokenSnapshot) -> float:
    field = snapshot.fields.get("liquidity_usd")
    if field is None:
        return -1.0
    value = _number(field.value, allow_zero=True)
    return value if value is not None else -1.0
