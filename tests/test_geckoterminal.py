from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import timedelta

import httpx

from memescope.config import GeckoTerminalConfig
from memescope.models import to_iso
from memescope.providers.demo import demo_address
from memescope.providers.geckoterminal import (
    GeckoTerminalReadOnlyProvider,
    _query_string,
    _sha256_text,
)
from memescope.risk import RiskEngine
from tests.helpers import FIXED_NOW

QUERY = _query_string({"page": 1, "include": "base_token,quote_token"})


def make_pool(tag: str, *, liquidity: float | str = 50000.0, created_at=None, price: str = "0.00042"):
    base_addr = demo_address(f"GkBase{tag}")
    quote_addr = demo_address(f"GkQuote{tag}")
    pool_addr = demo_address(f"GkPool{tag}")
    if created_at is None:
        created_at = FIXED_NOW - timedelta(hours=1)
    return {
        "data": {
            "id": f"solana_{pool_addr}",
            "type": "pool",
            "attributes": {
                "base_token_price_usd": price,
                "quote_token_price_usd": "150.0",
                "address": pool_addr,
                "name": f"SYN{tag} / SOL",
                "pool_created_at": to_iso(created_at),
                "fdv_usd": "100000.0",
                "market_cap_usd": None,
                "price_change_percentage": {"h24": "5.0"},
                "transactions": {"h24": {"buys": 120, "sells": 100, "buyers": 90, "sellers": 80}},
                "volume_usd": {"h24": "25000.0"},
                "reserve_in_usd": liquidity,
            },
            "relationships": {
                "base_token": {"data": {"id": f"solana_{base_addr}", "type": "token"}},
                "quote_token": {"data": {"id": f"solana_{quote_addr}", "type": "token"}},
                "dex": {"data": {"id": "raydium", "type": "dex"}},
            },
        },
        "included": [
            {
                "id": f"solana_{base_addr}",
                "type": "token",
                "attributes": {"address": base_addr, "name": f"Fixture {tag}", "symbol": f"SYN{tag}"},
            },
            {
                "id": f"solana_{quote_addr}",
                "type": "token",
                "attributes": {"address": quote_addr, "name": "Wrapped SOL", "symbol": "SOL"},
            },
        ],
    }


def new_pools_payload(*pools: dict) -> dict:
    data = []
    included = []
    for item in pools:
        data.append(item["data"])
        included.extend(item["included"])
    return {"data": data, "included": included}


def ohlcv_payload(candles: list[list]) -> dict:
    return {
        "data": {
            "id": "request-id",
            "type": "ohlcv_request_response",
            "attributes": {"ohlcv_list": candles},
        },
        "meta": {
            "base": {"name": "Fixture", "symbol": "SYN", "address": demo_address("GkBaseA")},
            "quote": {"name": "Wrapped SOL", "symbol": "SOL", "address": demo_address("GkQuoteA")},
        },
    }


def candle(ts: int, o=1.0, h=1.1, l=0.9, c=1.05, v=1000.0) -> list:
    return [ts, o, h, l, c, v]


def base_ts(delta_seconds: int = 0) -> int:
    return int((FIXED_NOW + timedelta(seconds=delta_seconds)).timestamp())


def gecko_config(**overrides) -> GeckoTerminalConfig:
    values = {"enabled": True}
    values.update(overrides)
    return GeckoTerminalConfig(**values)


def run(coro):
    return asyncio.run(coro)


def test_fetch_maps_documented_fields_with_field_provenance():
    pool_a = make_pool("A", liquidity=60000.0)
    pool_b = make_pool("B", liquidity=10000.0)
    requests_seen: list[httpx.Request] = []
    ohlcv_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.url.path == "/api/v2/networks/solana/new_pools":
            return httpx.Response(200, json=new_pools_payload(pool_a, pool_b))
        if "/ohlcv/minute" in request.url.path:
            ohlcv_requests.append(request)
            return httpx.Response(
                200,
                json=ohlcv_payload([
                    candle(base_ts(-600), 1.0, 1.1, 0.9, 1.05, 100.0),
                    candle(base_ts(-300), 1.05, 1.2, 1.0, 1.15, 120.0),
                ]),
            )
        raise AssertionError(f"unexpected request {request.url}")

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=1),
        transport=httpx.MockTransport(handler),
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    assert batch.errors == []
    assert batch.synthetic is False
    assert batch.source == "geckoterminal_keyless"
    assert batch.requests_used == 2  # one new_pools + one OHLCV (upper bound reserve is 4)
    assert batch.requests_used <= provider.planned_requests <= 5
    assert len(batch.snapshots) == 2

    first = batch.snapshots[0]
    assert first.chain == "solana"
    assert first.source == "geckoterminal_keyless"
    assert first.synthetic is False
    assert first.symbol == "SYNA"
    assert first.raw["base_token"]["address"] == demo_address("GkBaseA")
    assert first.raw["quote_token"]["address"] == demo_address("GkQuoteA")
    assert first.raw["endpoint"] == "/networks/solana/new_pools"
    assert first.raw["raw_ref"] and first.raw["raw_hash"]
    assert "not complete Solana coverage" in first.raw["note"]
    assert set(first.fields) == {
        "price_usd", "liquidity_usd", "volume_24h_usd", "buys_24h", "sells_24h", "pair_created_at"
    }
    for absent in (
        "mint_authority", "freeze_authority", "lp_lock_verifiable", "top10_holder_pct",
        "unique_wallets", "estimated_price_impact_pct", "wash_trade_repeat_ratio",
    ):
        assert absent not in first.fields
    for name, field in first.fields.items():
        assert field.source == "geckoterminal_keyless"
        assert field.synthetic is False
        assert field.verified is True
        assert field.chain == "solana"
        assert field.token_address == first.token_address
        assert field.pair_address == first.pair_address
        assert field.observed_at == FIXED_NOW
        assert field.endpoint == "/networks/solana/new_pools"
        assert field.query == QUERY
        assert field.raw_hash == batch.raw_responses[0]["sha256"]
        assert name in first.fields
    assert first.fields["pair_created_at"].source_timestamp == FIXED_NOW - timedelta(hours=1)
    assert first.fields["price_usd"].value == 0.00042
    assert first.fields["liquidity_usd"].value == 60000.0

    # New-pools request parameters and no auth headers.
    new_pools_request = requests_seen[0]
    assert new_pools_request.url.params["page"] == "1"
    assert new_pools_request.url.params["include"] == "base_token,quote_token"
    assert "x-cg-demo-api-key" not in new_pools_request.headers
    assert "authorization" not in new_pools_request.headers

    # OHLCV request/params and provenance for the highest-liquidity pool.
    assert len(ohlcv_requests) == 1
    ohlcv_request = ohlcv_requests[0]
    assert ohlcv_request.url.path == f"/api/v2/networks/solana/pools/{first.pair_address}/ohlcv/minute"
    assert ohlcv_request.url.params["aggregate"] == "5"
    assert ohlcv_request.url.params["limit"] == "100"
    assert ohlcv_request.url.params["currency"] == "usd"
    assert ohlcv_request.url.params["token"] == "base"
    assert len(batch.ohlcv_series) == 1
    series = batch.ohlcv_series[0]
    assert series["pool_address"] == first.pair_address
    assert series["chain"] == "solana"
    assert series["observed_at"] == to_iso(FIXED_NOW)
    assert series["interval_seconds"] == 300
    assert series["synthetic"] is False
    assert series["raw_hash"] == _sha256_text(series_raw_body(batch, "ohlcv"))
    assert len(series["candles"]) == 2
    assert series["candles"][0]["candle_at"] == to_iso(FIXED_NOW - timedelta(seconds=600))
    assert series["candles"][1]["candle_at"] == to_iso(FIXED_NOW - timedelta(seconds=300))
    assert "not guaranteed executable" in series["note"]

    # Raw responses preserve exact bodies and hashes.
    kinds = [record["kind"] for record in batch.raw_responses]
    assert kinds == ["new_pools", "ohlcv"]
    for record in batch.raw_responses:
        assert hashlib.sha256(record["body_text"].encode("utf-8")).hexdigest() == record["sha256"]
        assert record["synthetic"] is False
        assert record["fetched_at"] == to_iso(FIXED_NOW)


def series_raw_body(batch, kind: str) -> str:
    return next(record["body_text"] for record in batch.raw_responses if record["kind"] == kind)


def test_429_retries_with_bounded_backoff_and_retry_after():
    sleeps: list[float] = []
    calls = {"count": 0}
    payload = new_pools_payload(make_pool("A"))

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, text="rate limited")
        return httpx.Response(200, json=payload)

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=1, retry_backoff_seconds=0.5),
        transport=httpx.MockTransport(handler),
        sleep_fn=fake_sleep,
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    assert calls["count"] == 2
    assert batch.requests_used == 2
    assert provider.planned_requests == 2
    assert sleeps == [2.0]  # Retry-After honored above the 0.5s base backoff
    assert len(batch.snapshots) == 1
    assert batch.errors == []
    assert batch.raw_responses[0]["status_code"] == 429
    assert batch.raw_responses[0]["error"] == "HTTP_429_RETRYING"
    assert batch.raw_responses[1]["status_code"] == 200


def test_5xx_exhausts_bounded_retries_without_fabricating_values():
    sleeps: list[float] = []
    calls = {"count": 0}

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(503, text="service unavailable")

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=2, retry_backoff_seconds=1.0, max_requests_per_minute=5),
        transport=httpx.MockTransport(handler),
        sleep_fn=fake_sleep,
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    assert calls["count"] == 3  # one initial + two retries, never unbounded
    assert batch.requests_used == 3
    assert provider.planned_requests == 3
    assert sleeps == [1.0, 2.0]
    assert batch.snapshots == []
    assert batch.ohlcv_series == []
    assert any("NEW_POOLS_HTTP_503_AFTER_3_ATTEMPTS" in error for error in batch.errors)
    assert len(batch.raw_responses) == 3
    assert all(record["status_code"] == 503 for record in batch.raw_responses)


def test_4xx_and_malformed_json_are_not_retried_and_are_reported():
    calls = {"count": 0}

    def handler_400(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(400, json={"errors": ["bad query"]})

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=2),
        transport=httpx.MockTransport(handler_400),
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    assert calls["count"] == 1
    assert batch.snapshots == []
    assert any("NEW_POOLS_HTTP_400" in error for error in batch.errors)

    def handler_bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="{not valid json", headers={"content-type": "application/json"})

    provider2 = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=2),
        transport=httpx.MockTransport(handler_bad_json),
    )
    batch2 = run(provider2.fetch("solana", 20, FIXED_NOW))
    assert batch2.snapshots == []
    assert any("NEW_POOLS_MALFORMED_JSON" in error for error in batch2.errors)
    assert batch2.requests_used == 1
    record = batch2.raw_responses[0]
    assert record["sha256"] == _sha256_text("{not valid json")
    assert record["error"] == "MALFORMED_JSON"
    assert record["body_text"] == "{not valid json"


def test_incomplete_duplicate_and_invalid_pools_are_handled_without_invention():
    good = make_pool("A", liquidity=50000.0)
    duplicate = make_pool("A", liquidity=50000.0)
    missing_base_meta = make_pool("B")
    missing_base_meta["included"] = [
        item for item in missing_base_meta["included"]
        if item["attributes"].get("symbol") != "SYNB"
    ]
    invalid_liquidity = make_pool("C", liquidity="not-a-number")
    invalid_liquidity["data"]["attributes"]["base_token_price_usd"] = "bad-price"
    malformed = {"data": "not-an-object", "included": []}

    payload = new_pools_payload(good, duplicate, missing_base_meta, invalid_liquidity, malformed)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0),
        transport=httpx.MockTransport(handler),
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    # Pools A and C survive; B (missing base metadata) and malformed are skipped; duplicate A is deduped.
    assert len(batch.snapshots) == 2
    by_symbol = {snap.symbol: snap for snap in batch.snapshots}
    assert set(by_symbol) == {"SYNA", "SYNC"}
    assert "liquidity_usd" not in by_symbol["SYNC"].fields
    assert "price_usd" not in by_symbol["SYNC"].fields
    joined = " | ".join(batch.errors)
    assert "DUPLICATE_POOL_SKIPPED" in joined
    assert "POOL_SKIPPED" in joined
    assert "INVALID_OR_MISSING_LIQUIDITY" in joined
    assert "INVALID_OR_MISSING_PRICE" in joined


def test_page_cap_and_pool_limit_are_enforced_on_first_page_only():
    from memescope.providers.demo import BASE58_ALPHABET

    pools = [make_pool(f"A{BASE58_ALPHABET[i]}", liquidity=1000.0 + i) for i in range(25)]
    payload = new_pools_payload(*pools)
    request_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_urls.append(str(request.url))
        return httpx.Response(200, json=payload)

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_pools_per_page=20),
        transport=httpx.MockTransport(handler),
    )
    batch = run(provider.fetch("solana", 100, FIXED_NOW))
    assert len(batch.snapshots) == 25  # oversized responses are mapped, not silently dropped
    assert batch.coverage["reported_pool_count"] == 25
    assert batch.coverage["overflow_count"] == 5
    assert batch.requests_used == 1
    assert "NEW_POOLS_TRUNCATED_BY_PAGE_OR_TOKEN_LIMIT" in batch.errors
    assert "page=1" in request_urls[0]
    assert "page=2" not in request_urls[0]

    provider_small = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0),
        transport=httpx.MockTransport(handler),
    )
    batch_small = run(provider_small.fetch("solana", 3, FIXED_NOW))
    assert len(batch_small.snapshots) == 25
    assert batch_small.coverage["overflow_count"] == 22
    assert "NEW_POOLS_TRUNCATED_BY_PAGE_OR_TOKEN_LIMIT" in batch_small.errors


def test_malformed_ohlcv_candles_are_skipped_and_never_invented():
    pool = make_pool("A")
    ohlcv_fixture = ohlcv_payload([
        candle(base_ts(-900), 1.0, 1.1, 0.9, 1.05, 100.0),  # valid
        candle(base_ts(-900), 1.0, 1.1, 0.9, 1.06, 100.0),  # duplicate ts
        candle(base_ts(-600), 1.0, 0.8, 0.9, 1.05, 100.0),  # high < open/close
        [base_ts(-300), 1.0, 1.1, 0.9, 1.05],  # too short
        candle(base_ts(3600), 1.0, 1.1, 0.9, 1.05, 100.0),  # bucket starts in the future
        candle(base_ts(-600), 1.0, 1.2, 0.8, 1.1, 50.0),  # valid
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/new_pools"):
            return httpx.Response(200, json=new_pools_payload(pool))
        return httpx.Response(200, json=ohlcv_fixture)

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=1),
        transport=httpx.MockTransport(handler),
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    assert len(batch.ohlcv_series) == 1
    candles = batch.ohlcv_series[0]["candles"]
    assert [c["candle_at"] for c in candles] == [
        to_iso(FIXED_NOW - timedelta(seconds=900)), to_iso(FIXED_NOW - timedelta(seconds=600))
    ]
    joined = " | ".join(batch.errors)
    assert "OHLCV_DUPLICATE_CANDLE_SKIPPED" in joined
    assert "OHLCV_INVALID_RANGE" in joined
    assert "OHLCV_MALFORMED_CANDLE" in joined
    assert "OHLCV_FUTURE_OR_INVALID_TIMESTAMP" in joined
    assert all(c["interval_seconds"] == 300 for c in candles)


def test_unsupported_chain_and_disabled_provider_do_not_call_network():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(500)

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(enabled=False), transport=httpx.MockTransport(handler)
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    assert batch.errors == ["GECKOTERMINAL_DISABLED"]
    assert batch.requests_used == 0
    assert calls["count"] == 0

    provider2 = GeckoTerminalReadOnlyProvider(
        gecko_config(enabled=True), transport=httpx.MockTransport(handler)
    )
    batch2 = run(provider2.fetch("ethereum", 20, FIXED_NOW))
    assert batch2.errors == ["UNSUPPORTED_CHAIN:ethereum"]
    assert batch2.requests_used == 0
    assert calls["count"] == 0


def test_config_enforces_documented_conservative_request_budget():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="Planned GeckoTerminal requests"):
        GeckoTerminalConfig(enabled=True, max_retries=2, ohlcv_pools_per_scan=2, max_requests_per_minute=5)
    with pytest.raises(ValidationError, match="exceed max_requests_per_minute"):
        GeckoTerminalConfig(enabled=True, max_requests_per_minute=3, max_retries=1, ohlcv_pools_per_scan=1)
    with pytest.raises(ValidationError, match="not documented"):
        GeckoTerminalConfig(enabled=True, ohlcv_timeframe="minute", ohlcv_aggregate=4)
    with pytest.raises(ValidationError, match="https"):
        GeckoTerminalConfig(enabled=True, base_url="http://api.geckoterminal.com/api/v2")
    cfg = GeckoTerminalConfig(enabled=True)
    assert cfg.planned_requests_per_fetch <= 5
    assert cfg.max_pools_per_page <= 20
    assert cfg.page == 1


def test_recorded_ohlcv_observed_at_is_fetch_time_not_candle_time():
    pool = make_pool("A")
    ts = base_ts(-900)
    payload = ohlcv_payload([candle(ts, 1.0, 1.1, 0.9, 1.05, 100.0)])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/new_pools"):
            return httpx.Response(200, json=new_pools_payload(pool))
        return httpx.Response(200, json=payload)

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=1),
        transport=httpx.MockTransport(handler),
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    series = batch.ohlcv_series[0]
    assert series["observed_at"] == to_iso(FIXED_NOW)
    assert series["candles"][0]["candle_at"] == to_iso(FIXED_NOW + timedelta(seconds=-900))
    assert series["candles"][0]["candle_at"] != series["observed_at"]



def test_pool_refresh_uses_documented_endpoint_and_respects_request_budget():
    pool_a = make_pool("A", liquidity=50000.0)
    pool_b = make_pool("B", liquidity=40000.0)
    addr_a = pool_a["data"]["attributes"]["address"]
    addr_b = pool_b["data"]["attributes"]["address"]
    pools_by_address = {addr_a: pool_a, addr_b: pool_b}
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        for address, pool in pools_by_address.items():
            if request.url.path.endswith(f"/networks/solana/pools/{address}"):
                return httpx.Response(200, json={"data": pool["data"], "included": pool["included"]})
        return httpx.Response(404, json={"error": "not found"})

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0),
        transport=httpx.MockTransport(handler),
    )
    batch = run(provider.refresh_pools("solana", [addr_a, addr_b], FIXED_NOW, request_budget=1))
    assert len(requests_seen) == 1
    request = requests_seen[0]
    assert request.url.path == f"/api/v2/networks/solana/pools/{addr_a}"
    assert request.url.params["include"] == "base_token,quote_token"
    assert batch.requests_used == 1
    assert len(batch.snapshots) == 1
    assert batch.snapshots[0].pair_address == addr_a
    assert batch.snapshots[0].observed_at == FIXED_NOW
    assert batch.snapshots[0].fields["price_usd"].endpoint == f"/networks/solana/pools/{addr_a}"
    assert batch.errors == []
    assert batch.raw_responses[0]["kind"] == "pool_refresh"
    assert batch.raw_responses[0]["endpoint"] == f"/networks/solana/pools/{addr_a}"

    zero_budget = run(provider.refresh_pools("solana", [addr_a], FIXED_NOW, request_budget=0))
    assert zero_budget.requests_used == 0
    assert zero_budget.snapshots == []
    assert "POOL_REFRESH_REQUEST_BUDGET_EXHAUSTED" in zero_budget.errors


def test_unique_traders_and_decimals_map_with_provenance_and_missing_stays_unknown():
    pool = make_pool("UT")
    pool["data"]["attributes"]["transactions"]["h24"]["unique_traders"] = 37
    pool["included"][0]["attributes"]["decimals"] = 6
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=new_pools_payload(pool))
        ),
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    assert batch.errors == []
    snapshot = batch.snapshots[0]
    traders = snapshot.fields["unique_traders_h24"]
    assert traders.value == 37
    assert traders.verified is True
    assert traders.source == "geckoterminal_keyless"
    assert traders.endpoint == "/networks/solana/new_pools"
    assert traders.pair_address == snapshot.pair_address
    assert traders.observed_at == FIXED_NOW
    assert traders.raw_hash == batch.raw_responses[0]["sha256"]
    assert "unique_traders" in (traders.note or "")
    assert "not a cross-pool unique-wallet total" in (traders.note or "")
    assert "not proof of wash trading" in (traders.note or "")
    assert "unique_wallets" not in snapshot.fields
    assert "estimated_price_impact_pct" not in snapshot.fields
    assert snapshot.fields["base_token_decimals"].value == 6
    assert snapshot.raw["base_token"]["decimals"] == 6

    missing_pool = make_pool("UTM")
    missing_provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=new_pools_payload(missing_pool))
        ),
    )
    missing_batch = run(missing_provider.fetch("solana", 20, FIXED_NOW))
    missing_snapshot = missing_batch.snapshots[0]
    assert "unique_traders_h24" not in missing_snapshot.fields
    assert "base_token_decimals" not in missing_snapshot.fields
    assert "unique_wallets" not in missing_snapshot.fields

    for tag, bad_value in (("BNA", -1), ("BNB", "not-a-count"), ("BNC", 1.5), ("BND", True)):
        bad_pool = make_pool(tag)
        bad_pool["data"]["attributes"]["transactions"]["h24"]["unique_traders"] = bad_value
        bad_provider = GeckoTerminalReadOnlyProvider(
            gecko_config(ohlcv_pools_per_scan=0, max_retries=0),
            transport=httpx.MockTransport(
                lambda request, payload=new_pools_payload(bad_pool): httpx.Response(200, json=payload)
            ),
        )
        bad_batch = run(bad_provider.fetch("solana", 20, FIXED_NOW))
        assert "unique_traders_h24" not in bad_batch.snapshots[0].fields
        assert any("INVALID_UNIQUE_TRADERS_H24" in error for error in bad_batch.errors)

    null_pool = make_pool("UTNull")
    null_pool["data"]["attributes"]["transactions"]["h24"]["unique_traders"] = None
    null_provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=new_pools_payload(null_pool))
        ),
    )
    null_batch = run(null_provider.fetch("solana", 20, FIXED_NOW))
    assert "unique_traders_h24" not in null_batch.snapshots[0].fields
    assert not any("UNIQUE_TRADERS" in error for error in null_batch.errors)


def test_null_reserve_in_usd_remains_missing_liquidity_and_null_market_cap_not_claimed():
    pool = make_pool("NullLiq", liquidity=None)
    assert pool["data"]["attributes"]["market_cap_usd"] is None
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=new_pools_payload(pool))
        ),
    )
    batch = run(provider.fetch("solana", 20, FIXED_NOW))
    snapshot = batch.snapshots[0]
    assert "liquidity_usd" not in snapshot.fields
    assert "market_cap_usd" not in snapshot.fields
    assert any("INVALID_OR_MISSING_LIQUIDITY" in error for error in batch.errors)
