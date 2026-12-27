from __future__ import annotations

import math
from datetime import datetime
from typing import Any

import httpx

from memescope.models import FieldValue, TokenSnapshot, ensure_utc, to_iso
from memescope.providers.base import ProviderBatch, ProviderError

DOCS_URL = "https://docs.dexscreener.com/api/reference"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _integer(value: Any) -> int | None:
    number = _number(value)
    if number is None or number != int(number):
        return None
    return int(number)


class DexScreenerReadOnlyProvider:
    """Optional public, read-only market snapshots.

    This adapter intentionally supplies only fields present in the documented
    public response (price, liquidity, volume, transactions, pair creation time).
    It never supplies wallet, authority, holder, or LP-lock evidence, so the
    deterministic risk engine must keep those fields UNKNOWN and fail closed.
    """

    name = "dexscreener_readonly"
    synthetic = False

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float,
        search_queries: list[str],
        chains: list[str],
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.search_queries = search_queries
        self.chains = set(chains)

    async def fetch(self, chain: str, limit: int, now: datetime) -> ProviderBatch:
        now = ensure_utc(now)
        snapshots: list[TokenSnapshot] = []
        errors: list[str] = []
        requests_used = 0
        seen: set[str] = set()
        queries = self.search_queries[:3]
        headers = {"Accept": "application/json", "User-Agent": "MemeScopePaperLab/0.1 (read-only)"}

        async with httpx.AsyncClient(timeout=self.timeout_seconds, headers=headers, follow_redirects=False) as client:
            for query in queries:
                if len(snapshots) >= limit:
                    break
                requests_used += 1
                try:
                    response = await client.get(f"{self.base_url}/latest/dex/search", params={"q": query})
                    if response.status_code == 429:
                        errors.append("DexScreener rate limit reached (HTTP 429); no values fabricated")
                        break
                    if response.status_code != 200:
                        errors.append(f"DexScreener returned HTTP {response.status_code} for query {query!r}")
                        continue
                    payload = response.json()
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    errors.append(f"DexScreener timeout/network error: {type(exc).__name__}")
                    continue
                except ValueError:
                    errors.append(f"DexScreener returned malformed JSON for query {query!r}")
                    continue

                pairs = payload.get("pairs") if isinstance(payload, dict) else None
                if not isinstance(pairs, list):
                    errors.append(f"DexScreener response had no pairs list for query {query!r}")
                    continue
                for pair in pairs:
                    if len(snapshots) >= limit:
                        break
                    if not isinstance(pair, dict) or pair.get("chainId") != chain or chain not in self.chains:
                        continue
                    try:
                        snapshot = self._map_pair(pair, chain, now)
                    except (ValueError, TypeError) as exc:
                        errors.append(f"Skipped malformed DexScreener pair: {type(exc).__name__}")
                        continue
                    if snapshot.pair_key in seen:
                        continue
                    seen.add(snapshot.pair_key)
                    snapshots.append(snapshot)

        if requests_used == 0:
            raise ProviderError("No read-only provider query was configured")
        if not snapshots and errors:
            raise ProviderError("; ".join(errors))
        return ProviderBatch(
            snapshots=snapshots,
            errors=errors,
            source=self.name,
            synthetic=False,
            requests_used=requests_used,
        )

    def _map_pair(self, pair: dict[str, Any], chain: str, now: datetime) -> TokenSnapshot:
        base = pair.get("baseToken")
        if not isinstance(base, dict):
            raise ValueError("Missing base token")
        token_address = base.get("address")
        pair_address = pair.get("pairAddress")
        symbol = base.get("symbol")
        name = base.get("name") or symbol
        if not all(isinstance(item, str) and item.strip() for item in (token_address, pair_address, symbol, name)):
            raise ValueError("Missing token identity fields")
        if len(symbol) > 32 or len(name) > 120:
            raise ValueError("Token identity field too long")

        fields: dict[str, FieldValue] = {}

        def put(field_name: str, value: Any) -> None:
            if value is None:
                return
            fields[field_name] = FieldValue(
                value=value,
                observed_at=now,
                source=self.name,
                synthetic=False,
                verified=True,
                note=f"Public read-only field from {DOCS_URL}",
            )

        price = _number(pair.get("priceUsd"))
        if price is not None and price > 0:
            put("price_usd", price)

        liquidity = pair.get("liquidity")
        if isinstance(liquidity, dict):
            put("liquidity_usd", _number(liquidity.get("usd")))

        volume = pair.get("volume")
        if isinstance(volume, dict):
            put("volume_24h_usd", _number(volume.get("h24")))

        txns = pair.get("txns")
        h24 = txns.get("h24") if isinstance(txns, dict) else None
        if isinstance(h24, dict):
            put("buys_24h", _integer(h24.get("buys")))
            put("sells_24h", _integer(h24.get("sells")))

        created_ms = _integer(pair.get("pairCreatedAt"))
        if created_ms is not None and created_ms > 0:
            created_at = datetime.fromtimestamp(created_ms / 1000, tz=now.tzinfo)
            if created_at <= now:
                put("pair_created_at", to_iso(created_at))

        raw = {
            "provider": self.name,
            "documentation": DOCS_URL,
            "chainId": chain,
            "dexId": pair.get("dexId"),
            "pairAddress": pair_address,
            "baseToken": {"address": token_address, "symbol": symbol, "name": name},
            "quoteToken": pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else None,
            "priceUsd": pair.get("priceUsd"),
            "liquidity": liquidity if isinstance(liquidity, dict) else None,
            "volume": volume if isinstance(volume, dict) else None,
            "txns": txns if isinstance(txns, dict) else None,
            "pairCreatedAt": created_ms,
            "missing_security_fields": [
                "mint_authority",
                "freeze_authority",
                "lp_lock_verifiable",
                "top10_holder_pct",
                "unique_wallets",
                "wash_trade_repeat_ratio",
                "estimated_price_impact_pct",
            ],
        }
        return TokenSnapshot(
            chain=chain,
            token_address=token_address,
            pair_address=pair_address,
            symbol=symbol.strip(),
            name=name.strip(),
            source=self.name,
            synthetic=False,
            observed_at=now,
            fetched_at=now,
            fields=fields,
            raw=raw,
        )
