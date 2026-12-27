from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from memescope.collect import BoundedCollector
from memescope.config import GeckoTerminalConfig
from memescope.db import Database
from memescope.models import to_iso
from memescope.paper import PaperEngine
from memescope.providers.demo import DemoProvider
from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
from memescope.risk import RiskEngine
from memescope.scanner import Scanner
from memescope.smoke import (
    REQUIRED_SMOKE_FIELDS,
    build_one_shot_config,
    redact_error,
    run_smoke,
)
from tests.helpers import FIXED_NOW
from tests.test_geckoterminal import make_pool, new_pools_payload


def one_shot_gecko_config(**overrides) -> GeckoTerminalConfig:
    values = {
        "enabled": True,
        "max_retries": 0,
        "ohlcv_pools_per_scan": 0,
        "max_requests_per_minute": 5,
    }
    values.update(overrides)
    return GeckoTerminalConfig(**values)


def one_shot_provider(handler) -> GeckoTerminalReadOnlyProvider:
    return GeckoTerminalReadOnlyProvider(
        one_shot_gecko_config(), transport=httpx.MockTransport(handler)
    )


def build_scanner(config, db, provider) -> Scanner:
    paper = PaperEngine(db, config)
    paper.ensure_portfolio(FIXED_NOW)
    return Scanner(
        db=db,
        config=config,
        provider=provider,
        risk=RiskEngine(config),
        paper=paper,
    )


def test_one_shot_smoke_records_live_provenance_summary_and_paper_workflow(config, tmp_path):
    calls: list[httpx.Request] = []
    pool_a = make_pool("A", liquidity=60000.0)
    pool_b = make_pool("B", liquidity=10000.0)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=new_pools_payload(pool_a, pool_b))

    provider = one_shot_provider(handler)
    db_path = tmp_path / "smoke.db"
    summary = asyncio.run(
        run_smoke(config, db_path=str(db_path), now=FIXED_NOW, provider=provider)
    )

    assert len(calls) == 1
    request = calls[0]
    assert request.url.path == "/api/v2/networks/solana/new_pools"
    assert request.url.params["page"] == "1"
    assert request.url.params["include"] == "base_token,quote_token"
    assert "authorization" not in request.headers
    assert "x-cg-demo-api-key" not in request.headers
    assert provider.planned_requests == 1
    assert provider.max_requests_per_minute <= 5

    assert summary["status"] == "COMPLETED"
    assert summary["data_label"] == "LIVE_PROVIDER_DATA"
    assert summary["synthetic"] is False
    assert summary["provider"] == "geckoterminal_keyless"
    assert summary["chain"] == "solana"
    assert summary["retrieved_at"] == to_iso(FIXED_NOW)
    assert summary["returned_pool_count"] == 2
    assert summary["provider_reported_pool_count"] == 2
    assert summary["pool_ids"] == [
        f"solana:{pool_a['data']['attributes']['address']}",
        f"solana:{pool_b['data']['attributes']['address']}",
    ]
    assert summary["errors"] == []
    assert summary["raw_response_count"] == 1
    assert summary["raw_responses"][0]["status_code"] == 200
    assert len(summary["raw_responses"][0]["sha256"]) == 64
    assert summary["request_budget"]["planned_requests_per_scan"] == 1
    assert summary["request_budget"]["max_requests_per_minute"] <= 5
    assert summary["paper_workflow"]["paper_only"] is True
    assert summary["paper_workflow"]["assessments_recorded"] == 2
    assert summary["paper_workflow"]["reconciliation_ok"] is True
    assert "latest pools returned by provider" in summary["coverage_note"]
    assert "not complete Solana coverage" in summary["coverage_note"]

    for pool_summary in summary["pools"]:
        assert pool_summary["source"] == "geckoterminal_keyless"
        assert pool_summary["synthetic"] is False
        assert pool_summary["available_timestamps"]["local_observed_at"] == to_iso(FIXED_NOW)
        assert pool_summary["available_timestamps"]["first_seen_at"] == to_iso(FIXED_NOW)
        assert pool_summary["available_timestamps"]["provider_pair_created_at"] == to_iso(
            FIXED_NOW - timedelta(hours=1)
        )
        assert set(pool_summary["required_fields"]) == set(REQUIRED_SMOKE_FIELDS)
        assert all(item["present"] is True and item["fresh"] is True for item in pool_summary["required_fields"].values())
        assert pool_summary["risk_label"] == "HOLD_INSUFFICIENT_DATA"
        assert "mint_authority" in pool_summary["missing_critical_fields"]

    db = Database(str(db_path))
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_raw_responses")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 1
    raw_row = db.fetchone("SELECT * FROM provider_raw_responses")
    assert hashlib.sha256(raw_row["body_text"].encode("utf-8")).hexdigest() == raw_row["sha256"]
    assert raw_row["fetched_at"] == to_iso(FIXED_NOW)
    first_discovery = db.fetchone("SELECT first_seen_at, last_seen_at FROM pool_discovery ORDER BY pool_address LIMIT 1")
    assert first_discovery["first_seen_at"] == to_iso(FIXED_NOW)

    # Repeating a later smoke scan must not overwrite first_seen_at.
    later = FIXED_NOW + timedelta(seconds=180)
    summary2 = asyncio.run(
        run_smoke(config, db_path=str(db_path), now=later, provider=provider)
    )
    assert summary2["data_label"] == "LIVE_PROVIDER_DATA"
    updated = db.fetchone("SELECT first_seen_at, last_seen_at FROM pool_discovery ORDER BY pool_address LIMIT 1")
    assert updated["first_seen_at"] == first_discovery["first_seen_at"]
    assert updated["last_seen_at"] == to_iso(later)
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_raw_responses")["c"] == 2


def test_one_shot_smoke_reports_missing_or_invalid_fields_without_inventing(config, tmp_path):
    pool = make_pool("A")
    pool["data"]["attributes"]["base_token_price_usd"] = "not-a-number"
    pool["data"]["attributes"]["reserve_in_usd"] = "bad-liquidity"
    del pool["data"]["attributes"]["volume_usd"]

    provider = one_shot_provider(lambda request: httpx.Response(200, json=new_pools_payload(pool)))
    summary = asyncio.run(
        run_smoke(config, db_path=str(tmp_path / "missing.db"), now=FIXED_NOW, provider=provider)
    )
    assert summary["status"] == "COMPLETED_WITH_ERRORS"
    assert summary["returned_pool_count"] == 1
    fields = summary["pools"][0]["required_fields"]
    assert fields["price_usd"]["present"] is False
    assert fields["price_usd"]["fresh"] is False
    assert fields["liquidity_usd"]["present"] is False
    assert fields["volume_24h_usd"]["present"] is False
    assert fields["buys_24h"]["present"] is True
    assert any("INVALID_OR_MISSING_PRICE" in error for error in summary["errors"])
    assert any("INVALID_OR_MISSING_LIQUIDITY" in error for error in summary["errors"])
    assert any("INVALID_OR_MISSING_VOLUME_H24" in error for error in summary["errors"])


def test_one_shot_smoke_handles_malformed_json_timeout_and_429_with_one_request(config, tmp_path):
    malformed_calls = {"count": 0}

    def malformed_handler(request: httpx.Request) -> httpx.Response:
        malformed_calls["count"] += 1
        return httpx.Response(200, text="{not-json", headers={"content-type": "application/json"})

    malformed = asyncio.run(
        run_smoke(
            config,
            db_path=str(tmp_path / "malformed.db"),
            now=FIXED_NOW,
            provider=one_shot_provider(malformed_handler),
        )
    )
    assert malformed_calls["count"] == 1
    assert malformed["status"] == "COMPLETED_WITH_ERRORS"
    assert malformed["returned_pool_count"] == 0
    assert any("NEW_POOLS_MALFORMED_JSON" in error for error in malformed["errors"])
    assert malformed["raw_response_count"] == 1
    assert malformed["raw_responses"][0]["error"] == "MALFORMED_JSON"

    timeout_calls = {"count": 0}

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        timeout_calls["count"] += 1
        raise httpx.ReadTimeout("timed out", request=request)

    timed_out = asyncio.run(
        run_smoke(
            config,
            db_path=str(tmp_path / "timeout.db"),
            now=FIXED_NOW,
            provider=one_shot_provider(timeout_handler),
        )
    )
    assert timeout_calls["count"] == 1
    assert timed_out["status"] == "COMPLETED_WITH_ERRORS"
    assert timed_out["returned_pool_count"] == 0
    assert timed_out["provider_reached"] is False
    assert any("NETWORK_ERROR" in error for error in timed_out["errors"])
    assert timed_out["raw_response_count"] == 0

    rate_calls = {"count": 0}

    def rate_handler(request: httpx.Request) -> httpx.Response:
        rate_calls["count"] += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, text="rate limited")

    limited = asyncio.run(
        run_smoke(
            config,
            db_path=str(tmp_path / "rate.db"),
            now=FIXED_NOW,
            provider=one_shot_provider(rate_handler),
        )
    )
    assert rate_calls["count"] == 1  # one-shot mode performs no retry loop
    assert limited["status"] == "COMPLETED_WITH_ERRORS"
    assert limited["returned_pool_count"] == 0
    assert any("HTTP_429" in error for error in limited["errors"])
    assert limited["raw_responses"][0]["status_code"] == 429
    assert limited["raw_responses"][0]["error"] == "HTTP_429"
    assert limited["request_budget"]["max_retries_in_smoke_mode"] == 0


def test_one_shot_smoke_dedupes_duplicate_pools_and_labels_synthetic_fixture(config, tmp_path):
    pool = make_pool("A")
    duplicate_payload = new_pools_payload(pool, pool)
    provider = one_shot_provider(lambda request: httpx.Response(200, json=duplicate_payload))
    summary = asyncio.run(
        run_smoke(config, db_path=str(tmp_path / "dupe.db"), now=FIXED_NOW, provider=provider)
    )
    assert summary["status"] == "COMPLETED_WITH_ERRORS"
    assert summary["provider_reported_pool_count"] == 2
    assert summary["returned_pool_count"] == 1
    assert len(summary["pool_ids"]) == 1
    assert len(set(summary["pool_ids"])) == 1
    assert any("DUPLICATE_POOL_SKIPPED" in error for error in summary["errors"])

    fixture = asyncio.run(
        run_smoke(
            config,
            db_path=str(tmp_path / "fixture.db"),
            now=FIXED_NOW,
            provider=DemoProvider(),
        )
    )
    assert fixture["data_label"] == "SYNTHETIC_FIXTURE"
    assert fixture["synthetic"] is True
    assert fixture["provider"] == "synthetic_demo"
    assert "LIVE_PROVIDER_DATA" not in fixture["data_label"]
    assert "SYNTHETIC_FIXTURE" in fixture["coverage_note"]
    assert fixture["paper_workflow"]["paper_only"] is True


def test_one_shot_config_has_bounded_request_budget(config):
    smoke_config = build_one_shot_config(config)
    assert smoke_config.geckoterminal.max_retries == 0
    assert smoke_config.geckoterminal.ohlcv_pools_per_scan == 0
    assert smoke_config.geckoterminal.enabled is True
    assert smoke_config.geckoterminal.page == 1
    assert smoke_config.geckoterminal.planned_requests_per_fetch == 1
    assert smoke_config.geckoterminal.max_requests_per_minute <= 5


def test_redact_error_removes_urls_and_credentials():
    text = redact_error("failed https://user:very-secret@example.com/path?token=abc\nnext")
    assert "https://" not in text
    assert "very-secret" not in text
    assert "token=abc" not in text
    assert "[url]" in text
    assert "\n" not in text


def test_smoke_cli_fixture_output_is_labeled_synthetic_and_never_live(tmp_path, capsys):
    from memescope.smoke import main as smoke_main

    exit_code = smoke_main(["--fixture", "--db", str(tmp_path / "cli-smoke.db")])
    captured = capsys.readouterr().out.strip()
    assert exit_code == 0
    import json

    payload = json.loads(captured.splitlines()[-1])
    assert payload["data_label"] == "SYNTHETIC_FIXTURE"
    assert payload["synthetic"] is True
    assert payload["provider"] == "synthetic_demo"
    assert payload["returned_pool_count"] == 9
    assert "latest pools returned by provider" in payload["coverage_note"]


def test_bounded_collection_runs_bounded_scans_and_records_first_seen(config, tmp_path):
    pool = make_pool("A")
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json=new_pools_payload(pool))

    provider = one_shot_provider(handler)
    db = Database(str(tmp_path / "collect.db"))
    scanner = build_scanner(config, db, provider)
    times = iter([FIXED_NOW, FIXED_NOW + timedelta(seconds=61)])
    collector = BoundedCollector(
        scanner=scanner,
        max_scans=2,
        interval_seconds=0,
        now_fn=lambda: next(times),
    )
    result = asyncio.run(collector.run())
    assert result["status"] == "COMPLETED"
    assert result["data_label"] == "LIVE_PROVIDER_DATA"
    assert result["paper_trading_only"] is True
    assert result["scans_requested"] == 2
    assert result["scans_attempted"] == 2
    assert result["scans_completed"] == 2
    assert result["scans_failed"] == 0
    assert result["stopped_early"] is False
    assert calls["count"] == 2
    assert "latest pools returned by provider" in result["coverage_note"]
    assert db.fetchone("SELECT COUNT(*) AS c FROM scans WHERE trigger_type = 'collect'")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_raw_responses")["c"] == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments WHERE label = 'HOLD_INSUFFICIENT_DATA'")["c"] == 2
    discovery = db.fetchone("SELECT * FROM pool_discovery")
    assert discovery["first_seen_at"] == to_iso(FIXED_NOW)
    assert discovery["last_seen_at"] == to_iso(FIXED_NOW + timedelta(seconds=61))
    assert db.fetchone("SELECT COUNT(*) AS c FROM scan_leases")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0


def test_bounded_collection_stops_cleanly_and_releases_lease(config, tmp_path):
    stop_event = asyncio.Event()
    pool = make_pool("A")
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        stop_event.set()  # request stop while the first scan is completing
        return httpx.Response(200, json=new_pools_payload(pool))

    provider = one_shot_provider(handler)
    db = Database(str(tmp_path / "stop.db"))
    scanner = build_scanner(config, db, provider)
    collector = BoundedCollector(
        scanner=scanner,
        max_scans=5,
        interval_seconds=60,
        now_fn=lambda: FIXED_NOW,
    )
    result = asyncio.run(collector.run(stop_event=stop_event))
    assert result["status"] == "STOPPED_EARLY"
    assert result["stopped_early"] is True
    assert result["scans_requested"] == 5
    assert result["scans_attempted"] == 1
    assert result["scans_completed"] == 1
    assert calls["count"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM scans WHERE trigger_type = 'collect'")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM scan_leases")["c"] == 0
    assert result["scans"][0]["data_label"] == "LIVE_PROVIDER_DATA"


def test_bounded_collection_cannot_exceed_provider_request_limit(config, tmp_path):
    pool = make_pool("A")
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200, json=new_pools_payload(pool))

    provider = one_shot_provider(handler)  # 1 planned request, max 5/minute
    db = Database(str(tmp_path / "limit.db"))
    scanner = build_scanner(config, db, provider)
    collector = BoundedCollector(
        scanner=scanner,
        max_scans=6,
        interval_seconds=0,
        now_fn=lambda: FIXED_NOW,
    )
    result = asyncio.run(collector.run())
    assert calls["count"] == 5
    assert calls["count"] <= provider.max_requests_per_minute <= 5
    assert result["scans_attempted"] == 6
    assert result["scans_completed"] == 5
    assert result["scans_failed"] == 1
    assert any("rate limit" in error.lower() for error in result["scans"][-1]["errors"])
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] == 5
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 5
    assert db.fetchone("SELECT COUNT(*) AS c FROM scan_leases")["c"] == 0


def test_smoke_and_collection_sources_have_no_signing_or_submission_calls():
    package = Path(__file__).resolve().parents[1] / "memescope"
    for name in ("smoke.py", "collect.py"):
        source = (package / name).read_text(encoding="utf-8").lower()
        for forbidden in (
            "private_key",
            "seed_phrase",
            "sign_transaction",
            "send_transaction",
            "solana.rpc",
            "walletconnect",
            "swap_route",
        ):
            assert forbidden not in source, (name, forbidden)
