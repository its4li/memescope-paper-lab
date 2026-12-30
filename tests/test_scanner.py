from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest

from memescope.db import Database
from memescope.models import to_iso
from memescope.paper import PaperEngine
from memescope.providers.base import ProviderBatch, ProviderError
from memescope.providers.demo import DemoProvider
from memescope.risk import RiskEngine
from memescope.scanner import Scanner
from tests.helpers import FIXED_NOW


def build_scanner(config, db=None, provider=None):
    database = db or Database(":memory:")
    provider = provider or DemoProvider()
    risk = RiskEngine(config)
    paper = PaperEngine(database, config)
    paper.ensure_portfolio(FIXED_NOW)
    scanner = Scanner(db=database, config=config, provider=provider, risk=risk, paper=paper)
    return database, paper, scanner


class BrokenProvider:
    name = "broken_demo"
    synthetic = True

    async def fetch(self, chain, limit, now):
        raise ProviderError("Verified outage fixture; no values fabricated")


class DuplicateProvider:
    name = "duplicate_demo"
    synthetic = True

    def __init__(self, snapshots):
        self.snapshots = snapshots

    async def fetch(self, chain, limit, now):
        good = self.snapshots[0]
        return ProviderBatch(
            snapshots=[good, good.model_copy(deep=True)],
            source=self.name,
            synthetic=True,
            requests_used=1,
        )


def test_demo_scan_end_to_end_persists_synthetic_audit_trail(config):
    db, paper, scanner = build_scanner(config)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED"
    assert outcome.errors == []
    assert outcome.tokens_seen == 9
    assert outcome.passed == 1
    assert outcome.held == 3
    assert outcome.rejected == 5

    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 9
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 9
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots WHERE synthetic = 0")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments WHERE synthetic = 0")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments WHERE label = 'PAPER_BUY_CANDIDATE'")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments WHERE label = 'HOLD_INSUFFICIENT_DATA'")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments WHERE label = 'REJECT'")["c"] == 5

    opened = paper.get_open_position()
    assert opened is not None
    assert opened["position"]["symbol"] == "SYN-GOOD"
    assert opened["position"]["synthetic"] == 1
    trade = opened["trade"]
    assert trade["status"] == "OPEN"
    assert trade["synthetic"] == 1
    assert trade["entry_notional_usd"] == 6.0
    assert paper.reconcile()["ok"] is True

    scan_row = db.fetchone("SELECT * FROM scans WHERE id = ?", (outcome.scan_id,))
    assert scan_row["status"] == "COMPLETED"
    assert scan_row["synthetic"] == 1
    assert scan_row["tokens_seen"] == 9


def test_second_scan_does_not_duplicate_position_or_trade(config):
    db, paper, scanner = build_scanner(config)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.status == "COMPLETED"
    second = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=20)))
    assert second.status == "COMPLETED"
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM positions WHERE status = 'OPEN'")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM scans")["c"] == 2
    assert paper.reconcile()["ok"] is True


def test_database_lease_prevents_duplicate_scanner(config):
    db, paper, scanner = build_scanner(config)
    assert asyncio.run(scanner.run_scan(now=FIXED_NOW)).status == "COMPLETED"
    scans_before = db.fetchone("SELECT COUNT(*) AS c FROM scans")["c"]

    acquired, _ = scanner.acquire_lease(FIXED_NOW + timedelta(seconds=30), owner_id="other-process")
    assert acquired is True
    busy = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=30)))
    assert busy.status == "BUSY"
    assert "SCAN_ALREADY_RUNNING" in busy.errors
    assert db.fetchone("SELECT COUNT(*) AS c FROM scans")["c"] == scans_before

    scanner.release_lease(FIXED_NOW + timedelta(seconds=30), owner_id="other-process")
    recovered = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=31)))
    assert recovered.status == "COMPLETED"


def test_expired_lease_is_reclaimed_after_restart(config):
    db, paper, scanner = build_scanner(config)
    acquired, _ = scanner.acquire_lease(FIXED_NOW, owner_id="crashed-process")
    assert acquired is True
    # A fresh Scanner instance on the same database behaves like an app restart.
    _, _, restarted = build_scanner(config, db=db)
    busy = asyncio.run(restarted.run_scan(now=FIXED_NOW + timedelta(seconds=10)))
    assert busy.status == "BUSY"
    recovered = asyncio.run(restarted.run_scan(now=FIXED_NOW + timedelta(hours=1)))
    assert recovered.status == "COMPLETED"


def test_rate_limit_fails_scan_without_fabricating_values(config):
    config.app.max_requests_per_minute = 1
    db, paper, scanner = build_scanner(config)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.status == "COMPLETED"
    second = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=1)))
    assert second.status == "FAILED"
    assert any("rate limit" in error.lower() for error in second.errors)
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 9
    row = db.fetchone("SELECT * FROM scans WHERE id = ?", (second.scan_id,))
    assert row["status"] == "FAILED"
    assert "rate limit" in row["error"].lower()


def test_provider_outage_fails_scan_and_blocks_open_exit(config):
    db, paper, scanner = build_scanner(config)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.status == "COMPLETED"
    ledger_before = db.fetchone("SELECT COUNT(*) AS c FROM ledger")["c"]
    cash_before = paper.get_portfolio()["cash_balance_usd"]

    scanner.provider = BrokenProvider()
    failed = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=10)))
    assert failed.status == "FAILED"
    assert failed.tokens_seen == 0
    assert any("outage fixture" in error for error in failed.errors)
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 9  # no invented rows

    blocked = db.fetchone(
        "SELECT * FROM orders WHERE side = 'SELL' AND status = 'BLOCKED' ORDER BY id DESC LIMIT 1"
    )
    assert blocked is not None
    assert blocked["reason"] == "EXIT_QUOTE_UNAVAILABLE"
    assert paper.get_open_position() is not None
    assert db.fetchone("SELECT COUNT(*) AS c FROM ledger")["c"] == ledger_before
    assert paper.get_portfolio()["cash_balance_usd"] == cash_before
    assert paper.reconcile()["ok"] is True


def test_geckoterminal_scan_persists_raw_first_seen_ohlcv_and_immutable_times(config):
    import httpx

    from memescope.config import GeckoTerminalConfig
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import (
        base_ts, candle, gecko_config, make_pool, new_pools_payload, ohlcv_payload,
    )

    pool = make_pool("A", liquidity=50000.0, created_at=FIXED_NOW - timedelta(hours=1))
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if request.url.path.endswith("/new_pools"):
            return httpx.Response(200, json=new_pools_payload(pool))
        return httpx.Response(
            200,
            json=ohlcv_payload([
                candle(base_ts(-900), 1.0, 1.1, 0.9, 1.05, 100.0),
                candle(base_ts(-600), 1.05, 1.2, 1.0, 1.15, 120.0),
            ]),
        )

    provider = GeckoTerminalReadOnlyProvider(gecko_config(), transport=httpx.MockTransport(handler))
    db, paper, scanner = build_scanner(config, provider=provider)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.status == "COMPLETED", first.errors
    assert first.tokens_seen == 1
    assert first.held == 1
    assert calls["count"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots WHERE synthetic = 0")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments WHERE label = 'HOLD_INSUFFICIENT_DATA'")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_raw_responses")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM ohlcv_candles")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 2  # discovery + OHLCV actually used

    raw_rows = db.fetchall("SELECT * FROM provider_raw_responses ORDER BY id")
    assert [row["kind"] for row in raw_rows] == ["new_pools", "ohlcv"]
    import hashlib
    for row in raw_rows:
        assert hashlib.sha256(row["body_text"].encode("utf-8")).hexdigest() == row["sha256"]
        assert row["fetched_at"] == FIXED_NOW.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        assert row["synthetic"] == 0
    discovery = db.fetchone("SELECT * FROM pool_discovery")
    assert discovery["first_seen_at"] == FIXED_NOW.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert discovery["last_seen_at"] == discovery["first_seen_at"]
    assert discovery["first_provider"] == "geckoterminal_keyless"
    assert discovery["synthetic"] == 0
    first_snapshot = db.fetchone("SELECT payload_json, observed_at FROM snapshots ORDER BY id LIMIT 1")
    assert first_snapshot["observed_at"] == FIXED_NOW.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    # Second scan later: first_seen_at and stored observation times must not be rewritten.
    second_time = FIXED_NOW + timedelta(seconds=180)
    second = asyncio.run(scanner.run_scan(now=second_time))
    assert second.status == "COMPLETED", second.errors
    assert calls["count"] == 4
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 1
    updated = db.fetchone("SELECT * FROM pool_discovery")
    assert updated["first_seen_at"] == discovery["first_seen_at"]
    assert updated["last_seen_at"] == second_time.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert updated["first_scan_id"] == discovery["first_scan_id"]
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_raw_responses")["c"] == 4
    assert db.fetchone("SELECT COUNT(*) AS c FROM ohlcv_candles")["c"] == 4
    old_snapshot = db.fetchone("SELECT payload_json, observed_at FROM snapshots ORDER BY id LIMIT 1")
    assert old_snapshot["observed_at"] == first_snapshot["observed_at"]
    assert old_snapshot["payload_json"] == first_snapshot["payload_json"]
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0  # missing critical fields => HOLD, no trade
    assert paper.reconcile()["ok"] is True


def test_geckoterminal_planned_request_budget_is_enforced_by_scanner_rate_limit(config):
    import httpx

    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import base_ts, candle, gecko_config, make_pool, new_pools_payload, ohlcv_payload

    pool = make_pool("A", liquidity=50000.0, created_at=FIXED_NOW - timedelta(hours=1))
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if request.url.path.endswith("/new_pools"):
            return httpx.Response(200, json=new_pools_payload(pool))
        return httpx.Response(200, json=ohlcv_payload([candle(base_ts(-900), 1.0, 1.1, 0.9, 1.05, 100.0)]))

    provider = GeckoTerminalReadOnlyProvider(gecko_config(), transport=httpx.MockTransport(handler))
    db, paper, scanner = build_scanner(config, provider=provider)
    assert asyncio.run(scanner.run_scan(now=FIXED_NOW)).status == "COMPLETED"
    calls_after_first = calls["count"]

    # 4 requests reserved in the last minute; another 4-request scan cannot fit under 5/minute.
    limited = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=30)))
    assert limited.status == "FAILED"
    assert any("rate limit" in error.lower() for error in limited.errors)
    assert calls["count"] == calls_after_first  # rate-limited before any provider call
    assert db.fetchone("SELECT COUNT(*) AS c FROM scans WHERE status = 'FAILED'")["c"] == 1

    # After the one-minute window clears, a new scan is allowed again.
    later = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=61)))
    assert later.status == "COMPLETED", later.errors
    assert calls["count"] == calls_after_first + 2
    assert paper.reconcile()["ok"] is True


def test_provider_cannot_inject_unlabelled_synthetic_flag(config, snapshots):
    provider = DuplicateProvider(snapshots)
    db, paper, scanner = build_scanner(config, provider=provider)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED_WITH_ERRORS"
    assert outcome.tokens_seen == 1
    assert "DUPLICATE_PAIR_SKIPPED" in outcome.errors
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 1
    assert db.fetchone("SELECT synthetic FROM snapshots")["synthetic"] == 1


def _many_pools_payload(count: int):
    from memescope.providers.demo import BASE58_ALPHABET
    from tests.test_geckoterminal import make_pool, new_pools_payload

    pools = [
        make_pool(
            f"T{BASE58_ALPHABET[index]}",
            liquidity=1000.0 + index,
            created_at=FIXED_NOW - timedelta(hours=1),
        )
        for index in range(count)
    ]
    return pools, new_pools_payload(*pools)


def _gecko_handler_for_pools(pools, payload, calls, *, fail_first_ohlcv: bool = False):
    from tests.test_geckoterminal import base_ts, candle, ohlcv_payload

    state = {"ohlcv_failures": 1 if fail_first_ohlcv else 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/new_pools"):
            return httpx.Response(200, json=payload)
        if state["ohlcv_failures"] > 0:
            state["ohlcv_failures"] -= 1
            return httpx.Response(503, text="temporary fixture unavailable")
        return httpx.Response(
            200,
            json=ohlcv_payload([candle(base_ts(-900), 1.0, 1.1, 0.9, 1.05, 100.0)]),
        )

    return handler


def test_default_twelve_cap_evaluates_twelve_and_queues_rest_without_loss(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config

    pools, payload = _many_pools_payload(20)
    calls: list[str] = []
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(),
        transport=httpx.MockTransport(
            _gecko_handler_for_pools(pools, payload, calls)
        ),
    )
    db, paper, scanner = build_scanner(config, provider=provider)
    assert config.app.max_tokens_per_scan == 12
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED_PARTIAL"
    assert outcome.errors == []
    assert outcome.tokens_seen == 12
    coverage = outcome.coverage
    assert coverage["returned"] == 20
    assert coverage["evaluated"] == 12
    assert coverage["queued"] == 8
    assert coverage["deferred"] == 8
    assert coverage["excluded"] == 0
    assert coverage["complete"] is False
    assert "CANDIDATES_DEFERRED_TO_QUEUE" in coverage["partial_reasons"]
    expected_ids = {f"solana:{pool['data']['attributes']['address']}" for pool in pools}
    assert set(coverage["returned_pool_ids"]) == expected_ids
    assert set(coverage["evaluated_pool_ids"]) | set(coverage["deferred_pool_ids"]) == expected_ids
    assert set(coverage["evaluated_pool_ids"]).isdisjoint(coverage["deferred_pool_ids"])
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 20
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 12
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 20
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue WHERE status = 'PENDING'")["c"] == 8
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] <= provider.max_requests_per_minute <= 5
    assert sum(path.endswith("/new_pools") for path in calls) == 1
    serialized = outcome.serializable()
    assert serialized["coverage"]["returned"] == 20
    assert serialized["returned"] == 20
    assert serialized["evaluated"] == 12
    assert paper.reconcile()["ok"] is True


def test_configured_cap_below_page_size_queues_and_rotates_without_loss(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config

    config.app.max_tokens_per_scan = 5
    pools, payload = _many_pools_payload(20)
    expected_ids = {f"solana:{pool['data']['attributes']['address']}" for pool in pools}
    calls: list[str] = []
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0, max_requests_per_minute=5),
        transport=httpx.MockTransport(
            _gecko_handler_for_pools(pools, payload, calls)
        ),
    )
    db, paper, scanner = build_scanner(config, provider=provider)
    evaluated_across_scans: set[str] = set()
    for index in range(4):
        outcome = asyncio.run(
            scanner.run_scan(now=FIXED_NOW + timedelta(seconds=index * 61))
        )
        coverage = outcome.coverage
        assert outcome.status == "COMPLETED_PARTIAL"
        assert outcome.errors == []
        assert coverage["returned"] == 20
        assert coverage["evaluated"] == 5
        assert coverage["queued"] == 15
        assert coverage["deferred"] == 15
        assert coverage["excluded"] == 0
        assert coverage["complete"] is False
        assert "CANDIDATES_DEFERRED_TO_QUEUE" in coverage["partial_reasons"]
        evaluated_now = set(coverage["evaluated_pool_ids"])
        deferred_now = set(coverage["deferred_pool_ids"])
        assert len(evaluated_now) == 5
        assert len(deferred_now) == 15
        assert evaluated_now.isdisjoint(deferred_now)
        assert evaluated_now | deferred_now == expected_ids
        assert all(item["reason"] == "EVALUATION_CAP_DEFERRED" for item in coverage["deferred_pools"])
        assert evaluated_now.isdisjoint(evaluated_across_scans)
        evaluated_across_scans |= evaluated_now
    assert evaluated_across_scans == expected_ids
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 80
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 20
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 20
    assert db.fetchone("SELECT COUNT(DISTINCT first_seen_at) AS c FROM pool_discovery")["c"] == 1
    assert db.fetchone("SELECT first_seen_at FROM pool_discovery LIMIT 1")["first_seen_at"] == to_iso(FIXED_NOW)
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue WHERE status = 'PENDING'")["c"] == 15
    assert db.fetchone("SELECT MIN(evaluation_count) AS c FROM pool_evaluation_queue")["c"] == 1
    assert calls and len(calls) == 4
    assert paper.reconcile()["ok"] is True


def test_page_overflow_is_queued_and_reported_partial(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config

    pools, payload = _many_pools_payload(25)
    expected_ids = {f"solana:{pool['data']['attributes']['address']}" for pool in pools}
    calls: list[str] = []
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0, max_requests_per_minute=5),
        transport=httpx.MockTransport(
            _gecko_handler_for_pools(pools, payload, calls)
        ),
    )
    db, paper, scanner = build_scanner(config, provider=provider)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    coverage = outcome.coverage
    assert outcome.status == "COMPLETED_PARTIAL"
    assert outcome.errors == []
    assert coverage["returned"] == 25
    assert coverage["evaluated"] == 12
    assert coverage["queued"] == 13
    assert coverage["deferred"] == 13
    assert coverage["excluded"] == 0
    assert coverage["page_overflow"] == 5
    assert coverage["complete"] is False
    assert "CANDIDATES_DEFERRED_TO_QUEUE" in coverage["partial_reasons"]
    assert "PROVIDER_PAGE_OVERFLOW_QUEUED" in coverage["partial_reasons"]
    assert "NEW_POOLS_TRUNCATED_BY_PAGE_OR_TOKEN_LIMIT" in coverage["warnings"]
    assert set(coverage["returned_pool_ids"]) == expected_ids
    assert set(coverage["evaluated_pool_ids"]) | set(coverage["deferred_pool_ids"]) == expected_ids
    assert set(coverage["evaluated_pool_ids"]).isdisjoint(coverage["deferred_pool_ids"])
    assert len(coverage["deferred_pool_ids"]) == 13
    assert all(item["reason"] == "EVALUATION_CAP_DEFERRED" for item in coverage["deferred_pools"])
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 25
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 12
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue WHERE status = 'PENDING'")["c"] == 13
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue")["c"] == 25
    assert paper.reconcile()["ok"] is True


def test_global_request_budget_covers_new_pools_and_multiple_ohlcv(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config

    config.app.max_tokens_per_scan = 20
    pools, payload = _many_pools_payload(20)
    calls: list[str] = []
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=2, max_retries=0, max_requests_per_minute=5),
        transport=httpx.MockTransport(
            _gecko_handler_for_pools(pools, payload, calls)
        ),
    )
    assert provider.planned_requests == 3
    db, paper, scanner = build_scanner(config, provider=provider)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.status == "COMPLETED", first.errors
    assert first.coverage["evaluated"] == 20
    assert len(calls) == 3
    assert sum(path.endswith("/new_pools") for path in calls) == 1
    assert sum("/ohlcv/" in path for path in calls) == 2
    assert len(calls) <= provider.planned_requests <= provider.max_requests_per_minute <= 5
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_raw_responses")["c"] == 3

    limited = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=30)))
    assert limited.status == "FAILED"
    assert any("rate limit" in error.lower() for error in limited.errors)
    assert len(calls) == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 3

    later = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=61)))
    assert later.status == "COMPLETED", later.errors
    assert len(calls) == 6
    assert sum("/ohlcv/" in path for path in calls) == 4
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 6
    assert paper.reconcile()["ok"] is True


def test_global_request_budget_covers_ohlcv_retries(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config

    config.app.max_tokens_per_scan = 20
    pools, payload = _many_pools_payload(20)
    calls: list[str] = []

    async def no_wait(_seconds: float) -> None:
        return None

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=1, max_retries=1, max_requests_per_minute=5),
        transport=httpx.MockTransport(
            _gecko_handler_for_pools(pools, payload, calls, fail_first_ohlcv=True)
        ),
        sleep_fn=no_wait,
    )
    assert provider.planned_requests == 4
    db, paper, scanner = build_scanner(config, provider=provider)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED", outcome.errors
    assert outcome.coverage["evaluated"] == 20
    assert len(calls) == 3  # new_pools (1) + retried OHLCV (2)
    assert len(calls) <= provider.planned_requests <= provider.max_requests_per_minute <= 5
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 3
    limited = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=30)))
    assert limited.status == "FAILED"
    assert len(calls) == 3
    assert paper.reconcile()["ok"] is True



def _pool_detail_payload(pool):
    return {"data": pool["data"], "included": pool["included"]}


def _gecko_scripted_handler(new_pools_payloads, pool_payloads, calls, *, ohlcv_failures=0):
    from tests.test_geckoterminal import base_ts, candle, ohlcv_payload

    state = {"discover": 0, "ohlcv_failures": ohlcv_failures}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("/new_pools"):
            index = min(state["discover"], len(new_pools_payloads) - 1)
            state["discover"] += 1
            return httpx.Response(200, json=new_pools_payloads[index])
        if "/ohlcv/" in path:
            if state["ohlcv_failures"] > 0:
                state["ohlcv_failures"] -= 1
                return httpx.Response(503, text="temporary fixture unavailable")
            return httpx.Response(
                200,
                json=ohlcv_payload([candle(base_ts(-900), 1.0, 1.1, 0.9, 1.05, 100.0)]),
            )
        for address, pool in pool_payloads.items():
            if path.endswith(f"/pools/{address}"):
                return httpx.Response(200, json=_pool_detail_payload(pool))
        return httpx.Response(404, json={"error": "fixture not found"})

    return handler


def test_queue_limit_overflow_is_explicit_and_bounded(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config

    config.app.max_tokens_per_scan = 1
    config.app.max_queue_size = 3
    pools, payload = _many_pools_payload(5)
    expected_ids = {f"solana:{pool['data']['attributes']['address']}" for pool in pools}
    calls: list[str] = []
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0, max_requests_per_minute=5),
        transport=httpx.MockTransport(_gecko_scripted_handler([payload], {}, calls)),
    )
    db, paper, scanner = build_scanner(config, provider=provider)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    coverage = outcome.coverage
    assert outcome.status == "COMPLETED_PARTIAL"
    assert coverage["returned"] == 5
    assert coverage["evaluated"] == 1
    assert coverage["queued"] == 2
    assert coverage["deferred"] == 2
    assert coverage["excluded"] == 2
    assert coverage["complete"] is False
    assert "QUEUE_LIMIT_EXCEEDED" in coverage["partial_reasons"]
    evaluated = set(coverage["evaluated_pool_ids"])
    deferred = set(coverage["deferred_pool_ids"])
    excluded = set(coverage["excluded_pool_ids"])
    assert evaluated.isdisjoint(deferred) and evaluated.isdisjoint(excluded)
    assert deferred.isdisjoint(excluded)
    assert evaluated | deferred | excluded == expected_ids
    assert all(item["reason"] == "QUEUE_LIMIT_EXCEEDED" for item in coverage["excluded_pools"])
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue WHERE status = 'PENDING'")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 1
    assert paper.reconcile()["ok"] is True


def test_pending_pool_refreshes_from_pool_endpoint_without_overwriting_history(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config, make_pool, new_pools_payload

    config.app.max_tokens_per_scan = 1
    pools, payload_ab = _many_pools_payload(2)
    pool_a, pool_b = pools
    pool_b_addr = pool_b["data"]["attributes"]["address"]
    pool_b_fresh = make_pool("T2", liquidity=9999.0, price="0.00099", created_at=FIXED_NOW - timedelta(hours=1))
    pool_c = make_pool("TC", liquidity=1234.0, created_at=FIXED_NOW - timedelta(hours=1))
    payload_c = new_pools_payload(pool_c)
    calls: list[str] = []
    handler = _gecko_scripted_handler(
        [payload_ab, payload_c],
        {pool_b_addr: pool_b_fresh},
        calls,
    )
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0, max_requests_per_minute=5),
        transport=httpx.MockTransport(handler),
    )
    db, paper, scanner = build_scanner(config, provider=provider)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.status == "COMPLETED_PARTIAL"
    assert first.coverage["evaluated_pool_ids"] == [f"solana:{pool_a['data']['attributes']['address']}"]
    old_row = db.fetchone(
        "SELECT id, payload_json, observed_at, fetched_at FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, pool_b_addr),
    )
    assert old_row is not None
    discovery_before = db.fetchone(
        "SELECT first_seen_at, last_seen_at, source_created_at FROM pool_discovery WHERE pool_address = ?",
        (pool_b_addr,),
    )

    second_time = FIXED_NOW + timedelta(seconds=200)
    second = asyncio.run(scanner.run_scan(now=second_time))
    coverage = second.coverage
    key_b = f"solana:{pool_b_addr}"
    assert coverage["refreshed_pool_ids"] == [key_b]
    assert coverage["refresh_attempted"] == 1
    assert coverage["refresh_failures"] == []
    assert key_b in coverage["evaluated_pool_ids"]
    decision_record = next(
        item for item in coverage["evaluated_decisions"] if item["pool_id"] == key_b
    )
    assert decision_record["decision_mode"] == "POOL_REFRESH"
    assert decision_record["observed_at"] == to_iso(second_time)
    assert any(
        path.endswith(f"/networks/solana/pools/{pool_b_addr}") for path in calls
    )
    new_row = db.fetchone(
        "SELECT id, payload_json, observed_at, fetched_at FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, pool_b_addr),
    )
    assert new_row is not None
    assert int(new_row["id"]) != int(old_row["id"])
    assert new_row["observed_at"] == to_iso(second_time)
    assert new_row["observed_at"] != old_row["observed_at"]
    old_after = db.fetchone(
        "SELECT id, payload_json, observed_at, fetched_at FROM snapshots WHERE id = ?",
        (int(old_row["id"]),),
    )
    assert dict(old_after) == dict(old_row)
    assessment = db.fetchone(
        "SELECT * FROM assessments WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, pool_b_addr),
    )
    assert assessment is not None
    assert int(assessment["snapshot_id"]) == int(new_row["id"])
    assert decision_record["snapshot_id"] == int(new_row["id"])
    assert decision_record["assessment_id"] == int(assessment["id"])
    discovery_after = db.fetchone(
        "SELECT first_seen_at, last_seen_at, source_created_at FROM pool_discovery WHERE pool_address = ?",
        (pool_b_addr,),
    )
    assert discovery_after["first_seen_at"] == discovery_before["first_seen_at"]
    assert discovery_after["first_seen_at"] == to_iso(FIXED_NOW)
    assert discovery_after["last_seen_at"] == to_iso(second_time)
    assert discovery_after["source_created_at"] == discovery_before["source_created_at"]
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert paper.reconcile()["ok"] is True


class _RefreshFixtureProvider:
    name = "refresh_fixture_synthetic"
    synthetic = True
    planned_requests = 1

    def __init__(self, fetch_results, refresh_result, calls):
        self.fetch_results = list(fetch_results)
        self.refresh_result = refresh_result
        self.calls = calls

    async def fetch(self, chain, limit, now):
        self.calls.append(("fetch", now))
        result = self.fetch_results.pop(0)
        if callable(result):
            result = result(now)
        return ProviderBatch(
            snapshots=list(result.snapshots),
            errors=list(result.errors),
            source=self.name,
            synthetic=True,
            requests_used=1,
            raw_responses=list(result.raw_responses),
            ohlcv_series=list(result.ohlcv_series),
            coverage=dict(result.coverage),
        )

    async def refresh_pools(self, chain, pool_addresses, now, *, request_budget):
        self.calls.append(("refresh", list(pool_addresses), now, request_budget))
        result = self.refresh_result
        if callable(result):
            result = result(chain, pool_addresses, now, request_budget)
        return ProviderBatch(
            snapshots=list(result.snapshots),
            errors=list(result.errors),
            source=self.name,
            synthetic=True,
            requests_used=1,
            raw_responses=list(result.raw_responses),
            ohlcv_series=list(result.ohlcv_series),
            coverage=dict(result.coverage),
        )


def _demo_snapshot(symbol: str, now):
    from memescope.providers.demo import build_demo_snapshots

    return next(item for item in build_demo_snapshots(now=now) if item.symbol == symbol)


def _pending_good_setup(config, refresh_result, now2):
    from tests.helpers import at
    from memescope.providers.demo import build_demo_snapshots

    config.app.max_tokens_per_scan = 1
    calls: list[object] = []
    rug1 = _demo_snapshot("SYN-RUG", FIXED_NOW)
    good_old = _demo_snapshot("SYN-GOOD", FIXED_NOW)
    rug2 = _demo_snapshot("SYN-RUG", now2)
    good_fresh = at(_demo_snapshot("SYN-GOOD", now2), now2)
    first_batch = ProviderBatch(
        snapshots=[rug1, good_old],
        errors=[],
        source=_RefreshFixtureProvider.name,
        synthetic=True,
        requests_used=1,
    )
    second_batch = ProviderBatch(
        snapshots=[rug2],
        errors=[],
        source=_RefreshFixtureProvider.name,
        synthetic=True,
        requests_used=1,
    )
    provider = _RefreshFixtureProvider(
        [first_batch, second_batch],
        refresh_result(good_fresh) if callable(refresh_result) else refresh_result,
        calls,
    )
    db, paper, scanner = build_scanner(config, provider=provider)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    second = asyncio.run(scanner.run_scan(now=now2))
    return db, paper, scanner, provider, calls, first, second, rug1, good_old, good_fresh


def test_failed_refresh_keeps_pool_hold_and_cannot_open_paper_position(config):
    from memescope.risk import RiskEngine

    now2 = FIXED_NOW + timedelta(seconds=20)
    failure_batch = ProviderBatch(
        snapshots=[],
        errors=["POOL_REFRESH_HTTP_503_AFTER_1_ATTEMPTS"],
        source=_RefreshFixtureProvider.name,
        synthetic=True,
        requests_used=1,
    )
    db, paper, scanner, provider, calls, first, second, rug1, good_old, good_fresh = (
        _pending_good_setup(config, failure_batch, now2)
    )
    assert first.status == "COMPLETED_PARTIAL"
    assert paper.get_open_position() is None
    fetch_calls = [item for item in calls if item[0] == "fetch"]
    assert len(fetch_calls) == 2
    refresh_calls = [item for item in calls if item[0] == "refresh"]
    assert len(refresh_calls) == 1
    assert refresh_calls[0][1] == [good_old.pair_address]
    assert second.coverage["refresh_failed_pool_ids"] == [good_old.pair_key]
    assert second.coverage["refreshed_pool_ids"] == []
    assert "PENDING_REFRESH_FAILURES" in second.coverage["partial_reasons"]
    assert paper.get_open_position() is None
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assessment = db.fetchone(
        "SELECT * FROM assessments WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good_old.pair_address),
    )
    assert assessment is not None
    assert assessment["label"] == "HOLD_INSUFFICIENT_DATA"
    import json

    reasons = json.loads(assessment["reasons_json"])
    assert "PENDING_REFRESH_FAILED" in reasons
    assert any("REFRESH_FAILURE" in reason for reason in reasons)
    snap_row = db.fetchone(
        "SELECT * FROM snapshots WHERE id = ?", (int(assessment["snapshot_id"]),)
    )
    assert snap_row["observed_at"] == to_iso(FIXED_NOW)
    old_fresh_at_now2 = RiskEngine(config).assess(good_old, now2)
    assert old_fresh_at_now2.label == "PAPER_BUY_CANDIDATE"
    assert paper.reconcile()["ok"] is True


def test_valid_fresh_refresh_can_open_paper_position_and_records_snapshot_version(config):
    from tests.helpers import at

    def fresh_batch(snapshot):
        return ProviderBatch(
            snapshots=[snapshot],
            errors=[],
            source=_RefreshFixtureProvider.name,
            synthetic=True,
            requests_used=1,
        )

    now2 = FIXED_NOW + timedelta(seconds=20)
    db, paper, scanner, provider, calls, first, second, rug1, good_old, good_fresh = (
        _pending_good_setup(config, fresh_batch, now2)
    )
    assert first.status == "COMPLETED_PARTIAL"
    assert good_fresh.pair_address == good_old.pair_address
    assert second.coverage["refreshed_pool_ids"] == [good_old.pair_key]
    assert good_old.pair_address in second.coverage["evaluated_pool_ids"][0]
    decision_record = second.coverage["evaluated_decisions"][0]
    assert decision_record["decision_mode"] == "POOL_REFRESH"
    assert decision_record["label"] == "PAPER_BUY_CANDIDATE"
    opened = paper.get_open_position()
    assert opened is not None
    assert opened["position"]["symbol"] == "SYN-GOOD"
    trade = opened["trade"]
    assert int(trade["entry_assessment_id"]) == decision_record["assessment_id"]
    position = db.fetchone(
        "SELECT entry_snapshot_id, entry_assessment_id FROM positions WHERE status = 'OPEN'"
    )
    assert int(position["entry_snapshot_id"]) == decision_record["snapshot_id"]
    new_snapshot = db.fetchone(
        "SELECT * FROM snapshots WHERE id = ?", (decision_record["snapshot_id"],)
    )
    assert new_snapshot["observed_at"] == to_iso(now2)
    old_snapshot = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, good_old.pair_address),
    )
    assert int(old_snapshot["id"]) != int(new_snapshot["id"])
    assert old_snapshot["observed_at"] == to_iso(FIXED_NOW)
    assert paper.reconcile()["ok"] is True


def test_future_refreshed_snapshot_never_changes_earlier_replay_decision(config):
    import json

    from memescope.models import TokenSnapshot
    from memescope.replay import build_provider_replay_bars

    def fresh_batch(snapshot):
        updated = snapshot.model_copy(deep=True)
        updated.fields["liquidity_usd"].value = 43000.0
        updated.fields["price_usd"].value = 0.0005
        return ProviderBatch(
            snapshots=[updated],
            errors=[],
            source=_RefreshFixtureProvider.name,
            synthetic=True,
            requests_used=1,
        )

    now2 = FIXED_NOW + timedelta(seconds=20)
    db, paper, scanner, provider, calls, first, second, rug1, good_old, good_fresh = (
        _pending_good_setup(config, fresh_batch, now2)
    )
    old_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, good_old.pair_address),
    )
    new_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good_old.pair_address),
    )
    assert old_row is not None and new_row is not None
    assert old_row["observed_at"] == to_iso(FIXED_NOW)
    assert new_row["observed_at"] == to_iso(now2)
    assert int(old_row["id"]) != int(new_row["id"])
    decision_record = next(
        item for item in second.coverage["evaluated_decisions"]
        if item["pool_id"] == good_old.pair_key
    )
    assert decision_record["snapshot_id"] == int(new_row["id"])
    db_assessment = db.fetchone(
        "SELECT snapshot_id, label FROM assessments WHERE id = ?",
        (decision_record["assessment_id"],),
    )
    assert int(db_assessment["snapshot_id"]) == int(new_row["id"])
    assert db_assessment["label"] == "PAPER_BUY_CANDIDATE"

    discoveries = [
        TokenSnapshot.model_validate(json.loads(row["payload_json"]))
        for row in db.fetchall(
            "SELECT payload_json FROM snapshots WHERE chain = ? AND pair_address = ? ORDER BY id ASC",
            (good_old.chain, good_old.pair_address),
        )
    ]
    candle_at = FIXED_NOW - timedelta(seconds=300)
    candle = {
        "chain": good_old.chain,
        "pool_address": good_old.pair_address,
        "token_address": good_old.token_address,
        "provider": good_old.source,
        "synthetic": bool(good_old.synthetic),
        "candle_at": to_iso(candle_at),
        "observed_at": to_iso(FIXED_NOW),
        "interval_seconds": 300,
        "open": 1.0,
        "high": 1.1,
        "low": 0.9,
        "close": 1.05,
        "volume": 100.0,
        "provider_timestamp": None,
        "raw_hash": None,
        "endpoint": None,
    }
    bars, errors = build_provider_replay_bars(
        chain=good_old.chain,
        discoveries=discoveries,
        candles=[candle],
        replay_as_of=now2 + timedelta(seconds=60),
    )
    assert errors == []
    assert len(bars) == 1
    replay_snapshot = bars[0].snapshot
    assert replay_snapshot.raw["replay"]["discovery_observed_at"] == to_iso(FIXED_NOW)
    assert replay_snapshot.fields["liquidity_usd"].value == good_old.fields["liquidity_usd"].value
    assert replay_snapshot.fields["liquidity_usd"].value != 43000.0


def test_global_budget_refreshes_pending_pools_without_exceeding_five_per_minute(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config, make_pool, new_pools_payload

    config.app.max_tokens_per_scan = 20
    # Scan 1 returns 25 pools (more than the documented 20), cap 20 -> 5 pending.
    pools, payload_25 = _many_pools_payload(25)
    expected_ids = {f"solana:{pool['data']['attributes']['address']}" for pool in pools}
    refresh_map = {
        pool["data"]["attributes"]["address"]: pool for pool in pools
    }
    pool_d = make_pool("TD", liquidity=2222.0, created_at=FIXED_NOW - timedelta(hours=1))
    pool_d2 = make_pool("TE", liquidity=3333.0, created_at=FIXED_NOW - timedelta(hours=1))
    payload_d = new_pools_payload(pool_d)
    payload_d2 = new_pools_payload(pool_d2)
    calls: list[str] = []
    handler = _gecko_scripted_handler(
        [payload_25, payload_d, payload_d2],
        refresh_map,
        calls,
    )
    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0, max_requests_per_minute=5),
        transport=httpx.MockTransport(handler),
    )
    db, paper, scanner = build_scanner(config, provider=provider)

    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.coverage["returned"] == 25
    assert first.coverage["evaluated"] == 20
    assert first.coverage["deferred"] == 5
    calls_after_first = len(calls)
    assert calls_after_first == 1
    pending_after_first = db.fetchall(
        "SELECT * FROM pool_evaluation_queue WHERE status = 'PENDING' ORDER BY queued_at, id"
    )
    assert len(pending_after_first) == 5
    first_seen_by_pool = {
        row["pool_address"]: row["first_seen_at"]
        for row in db.fetchall("SELECT pool_address, first_seen_at FROM pool_discovery")
    }

    second = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=61)))
    second_calls = len(calls) - calls_after_first
    window_second = db.fetchone(
        "SELECT COUNT(*) AS c FROM provider_requests WHERE requested_at > ?",
        (to_iso(FIXED_NOW + timedelta(seconds=1)),),
    )["c"]
    assert window_second <= 5
    assert second_calls == 5  # 1 new_pools + 4 pending-pool refreshes this minute
    assert second.coverage["returned"] == 1
    assert second.coverage["refresh_attempted"] == 4
    assert len(second.coverage["refreshed_pool_ids"]) == 4
    assert second.coverage["refresh_deferred"] == 1
    assert "REFRESH_RATE_BUDGET_DEFERRED" in second.coverage["partial_reasons"]
    assert any(
        item["reason"] == "REFRESH_RATE_BUDGET_DEFERRED"
        for item in second.coverage["deferred_pools"]
    )
    deferred_row = db.fetchone(
        """
        SELECT * FROM pool_evaluation_queue
        WHERE status = 'PENDING' AND last_reason = 'REFRESH_RATE_BUDGET_DEFERRED'
        """
    )
    assert deferred_row is not None
    # Old pending pools got 4 refresh slots, and the newly returned pool was still evaluated.
    evaluated_second = set(second.coverage["evaluated_pool_ids"])
    assert f"solana:{pool_d['data']['attributes']['address']}" in evaluated_second
    assert len(evaluated_second) == 5
    assert second.coverage["excluded"] == 0

    third = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=122)))
    assert third.coverage["refresh_attempted"] == 1
    assert third.coverage["refreshed_pool_ids"] == [f"solana:{deferred_row['pool_address']}"]
    assert third.coverage["queued"] == 0
    assert f"solana:{pool_d2['data']['attributes']['address']}" in third.coverage["evaluated_pool_ids"]
    total_calls_third = len(calls)
    window_third = db.fetchone(
        "SELECT COUNT(*) AS c FROM provider_requests WHERE requested_at > ?",
        (to_iso(FIXED_NOW + timedelta(seconds=62)),),
    )["c"]
    assert window_third <= 5
    assert total_calls_third == 8  # 1 + (1 new_pools + 4 refreshes) + (1 new_pools + 1 refresh)
    # Every unique pool appears once in the durable queue (no duplicate enqueue).
    duplicate_check = db.fetchone(
        """
        SELECT COUNT(*) AS c FROM (
            SELECT provider, chain, pool_address, COUNT(*) AS n
            FROM pool_evaluation_queue GROUP BY provider, chain, pool_address HAVING n > 1
        )
        """
    )["c"]
    assert duplicate_check == 0
    queue_addresses = {
        row["pool_address"] for row in db.fetchall("SELECT pool_address FROM pool_evaluation_queue")
    }
    assert queue_addresses == set(address for address in refresh_map) | {
        pool_d["data"]["attributes"]["address"],
        pool_d2["data"]["attributes"]["address"],
    }
    for address, first_seen in first_seen_by_pool.items():
        row = db.fetchone("SELECT first_seen_at FROM pool_discovery WHERE pool_address = ?", (address,))
        assert row["first_seen_at"] == first_seen
    assert paper.reconcile()["ok"] is True


def test_gecko_request_budget_counts_discovery_ohlcv_retries_and_pending_refresh(config):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config, make_pool, new_pools_payload

    config.app.max_tokens_per_scan = 1
    pools, payload_two = _many_pools_payload(2)
    pool_b = pools[1]
    pool_b_addr = pool_b["data"]["attributes"]["address"]
    pool_c = make_pool("TC", liquidity=1234.0, created_at=FIXED_NOW - timedelta(hours=1))
    payload_c = new_pools_payload(pool_c)
    calls: list[str] = []
    handler = _gecko_scripted_handler(
        [payload_two, payload_c],
        {pool_b_addr: pool_b},
        calls,
        ohlcv_failures=1,  # first OHLCV request gets a 503 then retries
    )
    # Make the provider's retry sleep instant in the test.
    class _NoWait:
        async def __call__(self, _seconds):
            return None

    provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=1, max_retries=1, max_requests_per_minute=5),
        transport=httpx.MockTransport(handler),
        sleep_fn=_NoWait(),
    )
    db, paper, scanner = build_scanner(config, provider=provider)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.status == "COMPLETED_PARTIAL"
    calls_first = len(calls)
    assert calls_first <= 4
    second = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=61)))
    second_calls = len(calls) - calls_first
    reserved_second_minute = db.fetchone(
        "SELECT COUNT(*) AS c FROM provider_requests WHERE requested_at > ?",
        (to_iso(FIXED_NOW + timedelta(seconds=1)),),
    )["c"]
    assert second_calls <= reserved_second_minute <= 5
    assert any("/ohlcv/" in path for path in calls)
    assert any(path.endswith(f"/networks/solana/pools/{pool_b_addr}") for path in calls)
    assert second.coverage["refresh_attempted"] == 1
    assert second.coverage["refreshed_pool_ids"] == [f"solana:{pool_b_addr}"]
    assert paper.reconcile()["ok"] is True



@pytest.mark.parametrize(
    ("risk_impact", "expected_label", "expected_risk_impact", "entry_quote_expected"),
    [
        (2.5, "PAPER_BUY_CANDIDATE", 2.5, True),
        (5.0, "REJECT", 5.0, False),
        (-0.1, "PAPER_BUY_CANDIDATE", 0.0, True),
        (None, "HOLD_INSUFFICIENT_DATA", None, False),
    ],
)
def test_jupiter_price_impact_quote_feeds_risk_and_stays_paper_only(
    config, risk_impact, expected_label, expected_risk_impact, entry_quote_expected
):
    import json

    from memescope.config import QuoteConfig
    from memescope.models import FieldValue
    from memescope.providers.quote import ReadOnlyQuoteProvider, USDC_MINT

    snapshot = _demo_snapshot("SYN-GOOD", FIXED_NOW).model_copy(deep=True)
    snapshot.synthetic = False
    snapshot.source = "fixture_live_market"
    for value in snapshot.fields.values():
        value.synthetic = False
    snapshot.fields.pop("estimated_price_impact_pct", None)
    snapshot.fields["base_token_decimals"] = FieldValue(
        value=9,
        observed_at=FIXED_NOW,
        source="fixture_token_decimals",
        synthetic=False,
        verified=True,
        chain=snapshot.chain,
        token_address=snapshot.token_address,
        pair_address=snapshot.pair_address,
    )

    class OneSnapshotProvider:
        name = "fixture_live_market"
        synthetic = False
        planned_requests = 1

        async def fetch(self, chain, limit, now):
            return ProviderBatch(
                snapshots=[snapshot.model_copy(deep=True)],
                source=self.name,
                synthetic=False,
                requests_used=1,
            )

    calls: list[tuple[str, str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        input_mint = request.url.params["inputMint"]
        output_mint = request.url.params["outputMint"]
        amount_raw = int(request.url.params["amount"])
        calls.append((input_mint, output_mint, amount_raw))
        is_risk_quote = amount_raw == 1_000_000_000
        response = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "inAmount": str(amount_raw),
            "outAmount": str(amount_raw * 2000),
            "feeBps": 10,
            "requestId": f"impact-{len(calls)}",
            "transaction": None,
        }
        if is_risk_quote and risk_impact is not None:
            response["priceImpact"] = risk_impact
        elif not is_risk_quote:
            response["priceImpact"] = 0.1
        return httpx.Response(200, json=response)

    config.quote.enabled = True
    config.live_paper.enabled = True
    quote_source = ReadOnlyQuoteProvider(
        QuoteConfig(enabled=True, min_interval_seconds=0.0),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _delay: None,
        time_fn=lambda: 1000.0,
    )
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=quote_source, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    scanner = Scanner(
        db=db,
        config=config,
        provider=OneSnapshotProvider(),
        risk=RiskEngine(config),
        paper=paper,
        quote_source=quote_source,
    )

    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED"
    snapshot_id = outcome.coverage["evaluated_decisions"][0]["snapshot_id"]
    stored_snapshot = json.loads(
        db.fetchone("SELECT payload_json FROM snapshots WHERE id = ?", (snapshot_id,))["payload_json"]
    )
    decision_row = db.fetchone("SELECT * FROM assessments WHERE snapshot_id = ?", (snapshot_id,))
    assert decision_row["label"] == expected_label
    quote_evidence = stored_snapshot["raw"]["risk_price_impact_quote"]
    assert quote_evidence["risk_notional_usd"] == 1000.0

    if expected_risk_impact is None:
        assert "estimated_price_impact_pct" not in stored_snapshot["fields"]
        assert quote_evidence["reason"] == "RISK_IMPACT_VALUE_MISSING"
        assert outcome.held == 1
    else:
        field = stored_snapshot["fields"]["estimated_price_impact_pct"]
        assert field["value"] == pytest.approx(expected_risk_impact)
        assert field["verified"] is True
        assert field["source"] == "readonly_quote_v2"
        assert quote_evidence["risk_price_impact_pct"] == pytest.approx(expected_risk_impact)
        assert quote_evidence["provider_price_impact_pct"] == pytest.approx(risk_impact)
        breakdown = json.loads(decision_row["breakdown_json"])
        depth = next(item for item in breakdown if item["factor"] == "pool_depth_impact")
        assert depth["evidence"]["estimated_price_impact_pct"] == pytest.approx(
            expected_risk_impact
        )

    expected_amounts = [1_000_000_000]
    if entry_quote_expected:
        expected_amounts.append(6_000_000)
    assert [call[2] for call in calls] == expected_amounts
    assert calls[0][0] == USDC_MINT
    assert calls[0][1] == snapshot.token_address
    if entry_quote_expected:
        assert paper.get_open_position() is not None
        assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 1
    else:
        assert paper.get_open_position() is None
        assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert paper.reconcile()["ok"] is True


def test_stale_refresh_cannot_open_paper_position(config):
    now2 = FIXED_NOW + timedelta(seconds=20)
    stale_time = now2 - timedelta(seconds=200)

    def stale_batch(_snapshot):
        return ProviderBatch(
            snapshots=[_demo_snapshot("SYN-GOOD", stale_time)],
            errors=[],
            source=_RefreshFixtureProvider.name,
            synthetic=True,
            requests_used=1,
        )

    db, paper, scanner, provider, calls, first, second, rug1, good_old, good_fresh = (
        _pending_good_setup(config, stale_batch, now2)
    )
    assert first.status == "COMPLETED_PARTIAL"
    assert second.coverage["refreshed_pool_ids"] == [good_old.pair_key]
    assert second.coverage["refresh_failures"] == []
    decision_record = next(
        item for item in second.coverage["evaluated_decisions"]
        if item["pool_id"] == good_old.pair_key
    )
    assert decision_record["decision_mode"] == "POOL_REFRESH"
    assert decision_record["label"] == "HOLD_INSUFFICIENT_DATA"
    assert paper.get_open_position() is None
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    new_snapshot = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good_old.pair_address),
    )
    assert new_snapshot["observed_at"] == to_iso(stale_time)
    old_snapshot = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, good_old.pair_address),
    )
    assert old_snapshot["observed_at"] == to_iso(FIXED_NOW)
    assert paper.reconcile()["ok"] is True
