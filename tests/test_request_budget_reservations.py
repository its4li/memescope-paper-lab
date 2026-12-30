from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx

from memescope.models import to_iso
from memescope.providers.base import ProviderBatch
from tests.helpers import FIXED_NOW
from tests.test_scanner import (
    _gecko_scripted_handler,
    _many_pools_payload,
    build_scanner,
)


def _request_budget_recovery_scans(config, *, unknown_usage: bool):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config, make_pool, new_pools_payload

    config.app.max_tokens_per_scan = 12
    pools, first_payload = _many_pools_payload(15)
    refresh_map = {
        pool["data"]["attributes"]["address"]: pool
        for pool in pools
    }
    later_pool = make_pool("BUDGET_NEW", created_at=FIXED_NOW - timedelta(hours=1))
    later_payload = new_pools_payload(later_pool)
    calls: list[str] = []
    real_provider = GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=1, max_retries=1, max_requests_per_minute=5),
        transport=httpx.MockTransport(
            _gecko_scripted_handler([first_payload, later_payload], refresh_map, calls)
        ),
    )

    if unknown_usage:
        class UnknownUsageProvider:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            async def fetch(self, chain, limit, now):
                batch = await self._inner.fetch(chain, limit, now)
                batch.requests_used = None
                return batch

            async def refresh_pools(self, chain, addresses, now, *, request_budget):
                batch = await self._inner.refresh_pools(
                    chain, addresses, now, request_budget=request_budget
                )
                batch.requests_used = None
                return batch

        provider = UnknownUsageProvider(real_provider)
    else:
        provider = real_provider

    db, paper, scanner = build_scanner(config, provider=provider)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    second = asyncio.run(scanner.run_scan(now=FIXED_NOW + timedelta(seconds=61)))
    return db, paper, calls, first, second, real_provider


def test_known_fetch_usage_releases_two_of_four_reservations_for_three_refreshes(config):
    db, paper, calls, first, second, provider = _request_budget_recovery_scans(
        config, unknown_usage=False
    )
    assert provider.planned_requests == 4
    assert first.coverage["market_page_requests"] == 2
    assert first.coverage["queued"] == 3
    assert second.coverage["market_page_requests"] == 2
    assert second.coverage["refresh_attempted"] == 3
    assert len(second.coverage["refreshed_pool_ids"]) == 3
    assert second.coverage["refresh_deferred"] == 0
    second_window = db.fetchone(
        "SELECT COUNT(*) AS c FROM provider_requests WHERE requested_at > ?",
        (to_iso(FIXED_NOW + timedelta(seconds=1)),),
    )["c"]
    assert second_window == 5  # two actual fetch calls plus three refreshes
    assert len(calls) == 7
    assert paper.reconcile()["ok"] is True


def test_unknown_fetch_usage_keeps_reservations_and_allows_only_one_refresh(config):
    db, paper, calls, first, second, _provider = _request_budget_recovery_scans(
        config, unknown_usage=True
    )
    first_window = db.fetchone(
        "SELECT COUNT(*) AS c FROM provider_requests WHERE requested_at <= ?",
        (to_iso(FIXED_NOW + timedelta(seconds=1)),),
    )["c"]
    assert first.coverage["market_page_requests"] == 2
    assert first_window == 4  # unknown batch usage retains all planned reservations
    assert second.coverage["refresh_attempted"] == 1
    assert second.coverage["refresh_deferred"] == 2
    second_window = db.fetchone(
        "SELECT COUNT(*) AS c FROM provider_requests WHERE requested_at > ?",
        (to_iso(FIXED_NOW + timedelta(seconds=1)),),
    )["c"]
    assert second_window == 5  # four unknown fetch reservations plus one refresh reservation
    assert len(calls) == 5
    assert paper.reconcile()["ok"] is True


def test_unknown_or_invalid_usage_keeps_fetch_and_refresh_reservations(config):
    class PlannedProvider:
        name = "reservation_fixture"
        synthetic = False
        planned_requests = 4
        max_requests_per_minute = 5

    config.app.max_requests_per_minute = 5
    for invalid_usage in (None, -1, True, 1.5, "2"):
        db, _paper, scanner = build_scanner(config, provider=PlannedProvider())
        fetch_ids = scanner._reserve_requests(FIXED_NOW)
        assert len(fetch_ids) == 4
        scanner._finalize_request_reservations(fetch_ids, invalid_usage, FIXED_NOW)
        assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 4
        assert scanner._available_request_slots(FIXED_NOW) == 1

        refresh_ids = scanner._reserve_refresh_requests(FIXED_NOW, 1)
        assert len(refresh_ids) == 1
        scanner._finalize_request_reservations(refresh_ids, invalid_usage, FIXED_NOW)
        assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 5
        assert scanner._available_request_slots(FIXED_NOW) == 0


def test_known_refresh_usage_releases_only_its_unused_reservation_ids(config):
    class PlannedProvider:
        name = "reservation_fixture"
        synthetic = False
        planned_requests = 4
        max_requests_per_minute = 5

    config.app.max_requests_per_minute = 5
    db, _paper, scanner = build_scanner(config, provider=PlannedProvider())
    with db.transaction(immediate=True) as conn:
        cursor = conn.execute(
            "INSERT INTO provider_requests(provider, requested_at) VALUES (?, ?)",
            ("reservation_fixture", to_iso(FIXED_NOW)),
        )
        unrelated_id = int(cursor.lastrowid)
    refresh_ids = scanner._reserve_refresh_requests(FIXED_NOW, 3)
    assert len(refresh_ids) == 3
    scanner._finalize_request_reservations(refresh_ids, 1, FIXED_NOW)
    remaining = {
        int(row["id"])
        for row in db.fetchall(
            "SELECT id FROM provider_requests WHERE provider = ?", ("reservation_fixture",)
        )
    }
    assert remaining == {unrelated_id, refresh_ids[0]}


def test_unreported_provider_batch_request_usage_defaults_to_unknown():
    assert ProviderBatch().requests_used is None


def test_usage_above_reservation_is_accounted_before_refresh_capacity_is_computed(config):
    class PlannedProvider:
        name = "reservation_fixture"
        synthetic = False
        planned_requests = 4
        max_requests_per_minute = 5

    config.app.max_requests_per_minute = 5
    db, _paper, scanner = build_scanner(config, provider=PlannedProvider())
    fetch_ids = scanner._reserve_requests(FIXED_NOW)
    scanner._finalize_request_reservations(fetch_ids, 5, FIXED_NOW)
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 5
    assert scanner._available_request_slots(FIXED_NOW) == 0
