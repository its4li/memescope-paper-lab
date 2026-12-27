from __future__ import annotations

import asyncio
from datetime import timedelta

from memescope.db import Database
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
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 4  # conservative reserve incl. retries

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
