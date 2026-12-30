from __future__ import annotations

import hashlib

import httpx
import pytest
from pydantic import SecretStr

from memescope.providers.birdeye_holder import (
    BIRDEYE_HOLDER_ENDPOINT,
    BirdeyeHolderReadOnlyProvider,
)
from tests.helpers import FIXED_NOW
from tests.test_geckoterminal import make_pool, new_pools_payload, gecko_config


def test_holder_provider_uses_one_read_only_wallet_mode_get_and_hashes_response():
    requests: list[httpx.Request] = []
    response_bodies: list[bytes] = []
    body = {"success": True, "data": {"top10_hold_percent": 22.75}}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response = httpx.Response(200, json=body)
        response_bodies.append(response.content)
        return response

    provider = BirdeyeHolderReadOnlyProvider(
        SecretStr("fixture-secret"), transport=httpx.MockTransport(handler)
    )
    result = provider.get_top10_wallet_concentration(
        "So11111111111111111111111111111111111111112", FIXED_NOW
    )

    assert result.ok is True
    assert result.value_pct == 22.75
    assert result.endpoint == BIRDEYE_HOLDER_ENDPOINT
    assert result.raw_hash == hashlib.sha256(response_bodies[0]).hexdigest()
    assert len(requests) == 1
    request = requests[0]
    assert request.method == "GET"
    assert request.url.path == BIRDEYE_HOLDER_ENDPOINT
    assert request.url.params["mode"] == "wallet"
    assert request.url.params["limit"] == "10"
    assert request.headers["x-chain"] == "solana"
    assert request.headers["X-API-KEY"] == "fixture-secret"
    assert "fixture-secret" not in str(request.url)


@pytest.mark.parametrize(
    "status,payload,expected_reason",
    [
        (403, {"success": False, "data": {}}, "BIRDEYE_HOLDER_HTTP_403"),
        (200, {"success": True, "data": {"top10_hold_percent": True}}, "BIRDEYE_HOLDER_INVALID_TOP10_PERCENT"),
        (200, {"success": True, "data": {"top10_hold_percent": 101}}, "BIRDEYE_HOLDER_INVALID_TOP10_PERCENT"),
        (200, {"success": True, "data": {}}, "BIRDEYE_HOLDER_INVALID_TOP10_PERCENT"),
        (200, {"success": False, "data": {"top10_hold_percent": 10}}, "BIRDEYE_HOLDER_UNSUCCESSFUL_RESPONSE"),
    ],
)
def test_holder_provider_errors_fail_closed_without_retry(status, payload, expected_reason):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(status, json=payload)

    provider = BirdeyeHolderReadOnlyProvider(
        "fixture-secret", transport=httpx.MockTransport(handler)
    )
    result = provider.get_top10_wallet_concentration(
        "So11111111111111111111111111111111111111112", FIXED_NOW
    )
    assert result.ok is False
    assert result.value_pct is None
    assert result.reason == expected_reason
    assert calls["count"] == 1
    assert "fixture-secret" not in repr(result)


def test_scanner_reserves_monthly_holder_budget_and_persists_only_verified_field(config):
    from memescope.config import BirdeyeHolderConfig
    from memescope.db import Database, json_loads
    from memescope.paper import PaperEngine
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from memescope.risk import RiskEngine
    from memescope.scanner import Scanner

    config = config.model_copy(deep=True)
    config.birdeye_holder = BirdeyeHolderConfig(
        enabled=True,
        max_requests_per_scan=1,
        monthly_compute_unit_budget=30,
        api_key=SecretStr("fixture-secret"),
    )
    pool = make_pool("Holder", created_at=FIXED_NOW.replace(hour=11))
    market_calls: list[httpx.Request] = []
    holder_calls: list[httpx.Request] = []

    def market_handler(request: httpx.Request) -> httpx.Response:
        market_calls.append(request)
        return httpx.Response(200, json=new_pools_payload(pool))

    def holder_handler(request: httpx.Request) -> httpx.Response:
        holder_calls.append(request)
        return httpx.Response(200, json={"success": True, "data": {"top10HoldPercent": 23.5}})

    market_provider = GeckoTerminalReadOnlyProvider(
        gecko_config(max_retries=0, ohlcv_pools_per_scan=0),
        transport=httpx.MockTransport(market_handler),
    )
    holder_provider = BirdeyeHolderReadOnlyProvider(
        config.birdeye_holder.api_key,
        transport=httpx.MockTransport(holder_handler),
    )
    db = Database(":memory:")
    paper = PaperEngine(db, config)
    paper.ensure_portfolio(FIXED_NOW)
    scanner = Scanner(
        db=db,
        config=config,
        provider=market_provider,
        risk=RiskEngine(config),
        paper=paper,
        holder_source=holder_provider,
    )

    import asyncio
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert len(market_calls) == 1
    assert len(holder_calls) == 1
    assert outcome.coverage["birdeye_holder"]["entitlement_status"] == "VERIFIED_SUCCESS_THIS_SCAN"
    assert outcome.coverage["birdeye_holder"]["compute_unit_usage"]["compute_units_used"] == 30
    row = db.fetchone("SELECT payload_json FROM snapshots WHERE synthetic = 0")
    snapshot = json_loads(row["payload_json"], {})
    field = snapshot["fields"]["top10_holder_pct"]
    assert field["value"] == 23.5
    assert field["source"] == "birdeye_holder_wallet"
    assert field["verified"] is True
    assert len(field["raw_hash"]) == 64
    assert "fixture-secret" not in row["payload_json"]
    assert outcome.held == 1  # other missing critical inputs remain fail-closed
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0

    # The persistent 30-CU budget permits no second request this month.
    second = asyncio.run(scanner.run_scan(now=FIXED_NOW.replace(minute=1)))
    assert len(holder_calls) == 1
    assert second.coverage["birdeye_holder"]["compute_unit_usage"]["compute_units_used"] == 30
    assert second.coverage["birdeye_holder"]["failures"][0]["reason"] == "BIRDEYE_HOLDER_MONTHLY_CU_BUDGET_EXHAUSTED"


def test_smoke_mode_skips_optional_birdeye_holder_request(config):
    from memescope.config import BirdeyeHolderConfig
    from memescope.db import Database
    from memescope.paper import PaperEngine
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from memescope.risk import RiskEngine
    from memescope.scanner import Scanner

    config = config.model_copy(deep=True)
    config.birdeye_holder = BirdeyeHolderConfig(
        enabled=True,
        max_requests_per_scan=1,
        monthly_compute_unit_budget=30,
        api_key=SecretStr("fixture-secret"),
    )
    pool = make_pool("SmokeHolder", created_at=FIXED_NOW.replace(hour=11))
    market_calls: list[httpx.Request] = []
    holder_calls: list[httpx.Request] = []

    def market_handler(request: httpx.Request) -> httpx.Response:
        market_calls.append(request)
        return httpx.Response(200, json=new_pools_payload(pool))

    def holder_handler(request: httpx.Request) -> httpx.Response:
        holder_calls.append(request)
        return httpx.Response(200, json={"success": True, "data": {"top10_hold_percent": 12}})

    market_provider = GeckoTerminalReadOnlyProvider(
        gecko_config(max_retries=0, ohlcv_pools_per_scan=0),
        transport=httpx.MockTransport(market_handler),
    )
    holder_provider = BirdeyeHolderReadOnlyProvider(
        config.birdeye_holder.api_key,
        transport=httpx.MockTransport(holder_handler),
    )
    db = Database(":memory:")
    paper = PaperEngine(db, config)
    paper.ensure_portfolio(FIXED_NOW)
    scanner = Scanner(
        db=db,
        config=config,
        provider=market_provider,
        risk=RiskEngine(config),
        paper=paper,
        smoke_mode=True,
        holder_source=holder_provider,
    )

    import asyncio
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert len(market_calls) == 1
    assert holder_calls == []
    assert outcome.coverage["birdeye_holder"]["requests_reserved"] == 0
    assert outcome.coverage["birdeye_holder"]["skipped"][0]["reason"] == "BIRDEYE_HOLDER_DISABLED_IN_SMOKE_MODE"
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0


def test_holder_persistence_failure_does_not_feed_risk_decision(config, monkeypatch):
    from contextlib import contextmanager
    import sqlite3

    from memescope.config import BirdeyeHolderConfig
    from memescope.db import Database, json_loads
    from memescope.paper import PaperEngine
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from memescope.risk import RiskEngine
    from memescope.scanner import Scanner

    config = config.model_copy(deep=True)
    config.birdeye_holder = BirdeyeHolderConfig(
        enabled=True,
        max_requests_per_scan=1,
        monthly_compute_unit_budget=30,
        api_key=SecretStr("fixture-secret"),
    )
    pool = make_pool("HolderPersistFail", created_at=FIXED_NOW.replace(hour=11))

    def market_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=new_pools_payload(pool))

    holder_provider = BirdeyeHolderReadOnlyProvider(
        config.birdeye_holder.api_key,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"success": True, "data": {"top10_hold_percent": 23.5}}
            )
        ),
    )
    market_provider = GeckoTerminalReadOnlyProvider(
        gecko_config(max_retries=0, ohlcv_pools_per_scan=0),
        transport=httpx.MockTransport(market_handler),
    )
    db = Database(":memory:")
    paper = PaperEngine(db, config)
    paper.ensure_portfolio(FIXED_NOW)
    scanner = Scanner(
        db=db,
        config=config,
        provider=market_provider,
        risk=RiskEngine(config),
        paper=paper,
        holder_source=holder_provider,
    )

    original_transaction = db.transaction

    class FailingConnection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, params=()):
            if "UPDATE snapshots SET payload_json = ?" in sql:
                raise sqlite3.OperationalError("injected evidence persistence failure")
            return self.connection.execute(sql, params)

    @contextmanager
    def fail_evidence_update(immediate=False):
        with original_transaction(immediate=immediate) as connection:
            yield FailingConnection(connection)

    monkeypatch.setattr(db, "transaction", fail_evidence_update)
    assessed = []
    original_assess = scanner.risk.assess

    def capture_assessment(snapshot, now, **kwargs):
        assessed.append(snapshot.model_copy(deep=True))
        return original_assess(snapshot, now, **kwargs)

    monkeypatch.setattr(scanner.risk, "assess", capture_assessment)
    import asyncio
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))

    assert outcome.coverage["birdeye_holder"]["failures"][0]["reason"] == "HOLDER_EVIDENCE_PERSIST_FAILED"
    assert assessed and "top10_holder_pct" not in assessed[0].fields
    row = db.fetchone("SELECT payload_json FROM snapshots WHERE synthetic = 0")
    stored = json_loads(row["payload_json"], {})
    assert "top10_holder_pct" not in stored["fields"]
    assert outcome.held == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert paper.reconcile()["ok"] is True
