from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from memescope.collect import BoundedCollector
from memescope.config import GeckoTerminalConfig, MintAuthorityRpcConfig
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
from memescope.solana_mint import (
    SPL_TOKEN_PROGRAM_ID,
    MintAccountFetch,
    SolanaRpcGetAccountInfoSource,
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
    assert summary["counts"]["evaluations"] == 1
    assert summary["paper_orders_count"] == 0
    assert summary["paper_positions_count"] == 0
    fields = summary["pools"][0]["required_fields"]
    assert fields["price_usd"]["present"] is False
    assert fields["price_usd"]["fresh"] is False
    assert fields["liquidity_usd"]["present"] is False
    assert fields["volume_24h_usd"]["present"] is False
    assert fields["buys_24h"]["present"] is True
    pool_record = summary["pools"][0]
    assert pool_record["status"] == "EVALUATED"
    assert pool_record["score"] is not None
    assert pool_record["score_threshold"] == 65.0
    assert pool_record["risk_label"] == "HOLD_INSUFFICIENT_DATA"
    assert pool_record["risk_reason_codes"]
    assert any("INVALID_OR_MISSING_PRICE" in error for error in pool_record["provider_errors"])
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
    assert payload["counts"]["evaluations"] == 9
    assert payload["paper_orders_count"] >= 1
    assert payload["paper_positions_count"] >= 1
    assert payload["counts"]["paper_orders"] == payload["paper_orders_count"]
    assert payload["counts"]["paper_positions"] == payload["paper_positions_count"]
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



def test_smoke_per_pool_report_includes_status_scores_reasons_and_queue_counts(config, tmp_path):
    from tests.test_geckoterminal import gecko_config, new_pools_payload

    pools = [make_pool(f"R{chr(65 + index)}", liquidity=1000.0 + index) for index in range(14)]
    provider = one_shot_provider(
        lambda request: httpx.Response(200, json=new_pools_payload(*pools))
    )
    summary = asyncio.run(
        run_smoke(config, db_path=str(tmp_path / "report.db"), now=FIXED_NOW, provider=provider)
    )
    assert summary["status"] == "COMPLETED_PARTIAL"
    assert summary["evaluations_count"] == 12
    assert summary["queued_deferred_count"] == 2
    assert summary["counts"]["evaluations"] == 12
    assert summary["counts"]["queued_deferred_pools"] == 2
    assert summary["counts"]["excluded_pools"] == 0
    assert len(summary["pools"]) == 14
    evaluated = [item for item in summary["pools"] if item["status"] == "EVALUATED"]
    deferred = [item for item in summary["pools"] if item["status"] == "QUEUED_DEFERRED"]
    assert len(evaluated) == 12
    assert len(deferred) == 2
    for item in evaluated:
        assert item["risk_label"] == "HOLD_INSUFFICIENT_DATA"
        assert item["score"] is not None
        assert item["score_threshold"] == 65.0
        assert item["score_meets_threshold"] is (item["score"] >= 65.0)
        assert "CRITICAL_FIELD_UNKNOWN" in item["risk_reason_codes"]
        assert "mint_authority" in item["missing_critical_fields"]
    for item in deferred:
        assert item["queue_state"] == "PENDING"
        assert item["queue_defer_reason"] == "EVALUATION_CAP_DEFERRED"
        assert item["queue_or_exclusion_reason"] == "EVALUATION_CAP_DEFERRED"
        assert item["queued_at"] is not None
    assert summary["paper_orders_count"] == 0
    assert summary["paper_positions_count"] == 0


def test_smoke_reports_excluded_pool_reason_and_received_counts(config, tmp_path):
    good = make_pool("Good")
    bad = make_pool("NoMeta")
    bad["included"] = [
        item for item in bad["included"]
        if item["attributes"].get("symbol") != "SYNNoMeta"
    ]
    provider = one_shot_provider(
        lambda request: httpx.Response(200, json=new_pools_payload(good, bad))
    )
    summary = asyncio.run(
        run_smoke(config, db_path=str(tmp_path / "excluded.db"), now=FIXED_NOW, provider=provider)
    )
    assert summary["received_pool_count"] == 2
    assert summary["evaluations_count"] == 1
    assert summary["excluded_count"] == 1
    assert summary["counts"]["excluded_pools"] == 1
    assert summary["provider_errors"]
    by_status = {item["status"]: item for item in summary["pools"]}
    assert "EVALUATED" in by_status
    assert "EXCLUDED" in by_status
    excluded = by_status["EXCLUDED"]
    assert "POOL_SKIPPED" in excluded["exclusion_reason"]
    assert excluded["queue_or_exclusion_reason"] == excluded["exclusion_reason"]


def test_smoke_injected_gecko_provider_with_retry_and_ohlcv_enabled_makes_one_get(
    config, tmp_path
):
    from memescope.models import TokenSnapshot, to_iso as _to_iso
    from memescope.db import json_dumps
    from memescope.providers.demo import demo_address

    db_path = tmp_path / "pending-smoke.db"
    db = Database(str(db_path))
    token_address = demo_address("SmokePendingToken")
    pool_address = demo_address("SmokePendingPool")
    pending_snapshot = TokenSnapshot(
        chain="solana",
        token_address=token_address,
        pair_address=pool_address,
        symbol="SMK-PENDING",
        name="Pending Smoke Pool",
        source="geckoterminal_keyless",
        synthetic=False,
        observed_at=FIXED_NOW,
        fetched_at=FIXED_NOW,
        fields={},
        raw={},
    )
    db.execute(
        """
        INSERT INTO pool_evaluation_queue(
            provider, chain, pool_address, token_address, snapshot_json,
            observed_at, fetched_at, first_seen_at, queued_at, last_reason,
            synthetic, status, evaluation_count
        ) VALUES (?, 'solana', ?, ?, ?, ?, ?, ?, ?, 'EVALUATION_CAP_DEFERRED', 0, 'PENDING', 0)
        """,
        (
            "geckoterminal_keyless",
            pool_address,
            token_address,
            json_dumps(pending_snapshot.serializable()),
            _to_iso(FIXED_NOW),
            _to_iso(FIXED_NOW),
            _to_iso(FIXED_NOW),
            _to_iso(FIXED_NOW),
        ),
    )
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, text="rate limited")

    enabled_provider_config = GeckoTerminalConfig(
        enabled=True,
        max_retries=1,
        ohlcv_pools_per_scan=1,
        max_requests_per_minute=5,
    )
    provider = GeckoTerminalReadOnlyProvider(
        enabled_provider_config,
        transport=httpx.MockTransport(handler),
    )
    assert provider.planned_requests == 4
    summary = asyncio.run(
        run_smoke(config, db_path=str(db_path), now=FIXED_NOW, provider=provider)
    )
    assert calls["count"] == 1  # exactly one new_pools GET, no retry/OHLCV/refresh GET
    assert provider.config.max_retries == 1
    assert provider.config.ohlcv_pools_per_scan == 1
    assert len(summary["raw_responses"]) == 1
    assert summary["raw_responses"][0]["kind"] == "new_pools"
    assert summary["raw_responses"][0]["status_code"] == 429
    assert summary["request_budget"]["planned_requests_per_scan"] == 1
    assert summary["request_budget"]["max_retries_in_smoke_mode"] == 0
    assert summary["request_budget"]["ohlcv_pools_per_scan_in_smoke_mode"] == 0
    assert summary["request_budget"]["pending_pool_refresh_in_smoke_mode"] is False
    assert summary["queued_deferred_count"] >= 1
    assert summary["counts"]["queued_deferred_pools"] >= 1
    assert summary["paper_orders_count"] == 0
    assert summary["paper_positions_count"] == 0
    assert any("HTTP_429" in error for error in summary["errors"])
    record = next(item for item in summary["pools"] if item["pool_address"] == pool_address)
    assert record["status"] == "QUEUED_DEFERRED"
    assert record["queue_or_exclusion_reason"] == "SMOKE_NO_PENDING_REFRESH"
    queue_row = db.fetchone(
        "SELECT status, last_reason FROM pool_evaluation_queue WHERE pool_address = ?",
        (pool_address,),
    )
    assert queue_row["status"] == "PENDING"
    assert queue_row["last_reason"] == "SMOKE_NO_PENDING_REFRESH"


def test_smoke_default_provider_is_one_get_even_with_retry_and_ohlcv_config(config, tmp_path):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, text="rate limited")

    smoke_config = config.model_copy(deep=True)
    smoke_config.data_mode = "geckoterminal"
    smoke_config.geckoterminal = GeckoTerminalConfig(
        enabled=True,
        max_retries=1,
        ohlcv_pools_per_scan=1,
        max_requests_per_minute=5,
    )
    summary = asyncio.run(
        run_smoke(
            smoke_config,
            db_path=str(tmp_path / "default-smoke.db"),
            now=FIXED_NOW,
            transport=httpx.MockTransport(handler),
        )
    )
    assert calls["count"] == 1
    assert summary["raw_response_count"] == 1
    assert summary["raw_responses"][0]["status_code"] == 429
    assert summary["request_budget"]["planned_requests_per_scan"] == 1
    assert summary["evaluations_count"] == 0


class _CountingMintSource:
    name = "mint_authority_rpc_getAccountInfo"
    synthetic = False

    def __init__(self, data: bytes):
        self.data = data
        self.endpoint = "https://rpc.example.invalid"
        self.calls: list[tuple[str, object]] = []

    async def get_account_info(self, mint_address, now):
        self.calls.append((mint_address, now))
        return MintAccountFetch(
            mint_address=mint_address,
            source=self.name,
            endpoint=self.endpoint,
            observed_at=now,
            owner_program=SPL_TOKEN_PROGRAM_ID,
            data=self.data,
            slot=77,
        )


def test_smoke_20_pools_with_rpc_enabled_looks_up_only_12_selected_pools(config, tmp_path):
    import json

    from tests.test_solana_mint import mint_account_bytes

    config.mint_authority_rpc = MintAuthorityRpcConfig(
        enabled=True, url="https://rpc.example.invalid"
    )
    tags = "ABCDEFGHJKLMNPQRSTUV"
    pools = [make_pool(f"Pool{tags[index]}", liquidity=1000.0 + index) for index in range(20)]
    provider = one_shot_provider(
        lambda request: httpx.Response(200, json=new_pools_payload(*pools))
    )
    source = _CountingMintSource(
        mint_account_bytes(mint_authority=None, freeze_authority=None)
    )
    db_path = tmp_path / "rpc-capped-smoke.db"
    summary = asyncio.run(
        run_smoke(
            config,
            db_path=str(db_path),
            now=FIXED_NOW,
            provider=provider,
            mint_account_source=source,
        )
    )
    assert summary["status"] == "COMPLETED_PARTIAL"
    assert summary["errors"] == []
    assert summary["evaluations_count"] == 12
    assert summary["queued_deferred_count"] == 8
    assert summary["market_page_requests"] == 1
    assert summary["authority_lookup_requests"] == 12
    assert summary["request_budget"]["market_page_requests"] == 1
    assert summary["request_budget"]["authority_lookup_requests"] == 12
    assert summary["request_budget"]["authority_rpc_enabled"] is True
    assert len(source.calls) == 12
    evaluated_records = [item for item in summary["pools"] if item["status"] == "EVALUATED"]
    deferred_records = [item for item in summary["pools"] if item["status"] == "QUEUED_DEFERRED"]
    assert len(evaluated_records) == 12
    assert len(deferred_records) == 8
    evaluated_tokens = {item["token_address"] for item in evaluated_records}
    deferred_tokens = {item["token_address"] for item in deferred_records}
    called_tokens = {address for address, _ in source.calls}
    assert called_tokens == evaluated_tokens
    assert called_tokens.isdisjoint(deferred_tokens)

    db = Database(str(db_path))
    for record in summary["pools"]:
        row = db.fetchone(
            "SELECT payload_json FROM snapshots WHERE pair_address = ? ORDER BY id DESC LIMIT 1",
            (record["pool_address"],),
        )
        payload = json.loads(row["payload_json"])
        if record["status"] == "EVALUATED":
            assert payload["raw"]["authority_evidence"]["status"] == "VERIFIED"
            assert payload["fields"]["mint_authority"]["verified"] is True
            assert payload["raw"]["authority_evidence"]["slot"] == 77
        else:
            assert "authority_evidence" not in payload["raw"]
            assert "mint_authority" not in payload["fields"]


def test_smoke_rpc_disabled_or_not_explicitly_enabled_performs_zero_lookups(config, tmp_path):
    from tests.test_solana_mint import mint_account_bytes

    config.mint_authority_rpc = MintAuthorityRpcConfig(
        enabled=False, url="https://rpc.example.invalid"
    )
    tags = "WXYZ"
    pools = [make_pool(f"Disabled{tags[index]}", liquidity=1000.0 + index) for index in range(4)]
    provider = one_shot_provider(
        lambda request: httpx.Response(200, json=new_pools_payload(*pools))
    )
    source = _CountingMintSource(
        mint_account_bytes(mint_authority=None, freeze_authority=None)
    )
    db_path = tmp_path / "rpc-disabled-smoke.db"
    summary = asyncio.run(
        run_smoke(
            config,
            db_path=str(db_path),
            now=FIXED_NOW,
            provider=provider,
            mint_account_source=source,
        )
    )
    assert len(source.calls) == 0
    assert summary["authority_lookup_requests"] == 0
    assert summary["request_budget"]["authority_lookup_requests"] == 0
    assert summary["request_budget"]["authority_rpc_enabled"] is False
    assert summary["market_page_requests"] == 1
    assert summary["authority_rpc_lookups"] == 0
    db = Database(str(db_path))
    for row in db.fetchall("SELECT payload_json FROM snapshots"):
        assert "authority_evidence" not in row["payload_json"]
        assert "mint_authority" not in row["payload_json"]


def test_smoke_path_bearing_rpc_endpoint_never_persisted_or_logged(config, tmp_path, caplog):
    import json
    import logging

    from tests.test_solana_mint import mint_account_bytes, rpc_account_response

    subdomain_secret = "SMOKEFAKEHOSTSECRET5565"
    secret = "SMOKEFAKESECRETPATH5566"
    raw_url = f"https://{subdomain_secret}.rpc.example.invalid/v1/{secret}"
    config.mint_authority_rpc = MintAuthorityRpcConfig(enabled=True, url=raw_url)
    pool = make_pool("Secret")
    provider = one_shot_provider(
        lambda request: httpx.Response(200, json=new_pools_payload(pool))
    )
    account_data = mint_account_bytes(mint_authority=None, freeze_authority=None)
    calls: list[httpx.Request] = []

    def rpc_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=rpc_account_response(account_data, slot=88))

    source = SolanaRpcGetAccountInfoSource(raw_url, transport=httpx.MockTransport(rpc_handler))
    db_path = tmp_path / "rpc-secret-smoke.db"
    with caplog.at_level(logging.DEBUG):
        summary = asyncio.run(
            run_smoke(
                config,
                db_path=str(db_path),
                now=FIXED_NOW,
                provider=provider,
                mint_account_source=source,
            )
        )
    assert len(calls) == 1
    assert calls[0].url.host == f"{subdomain_secret}.rpc.example.invalid".lower()
    assert calls[0].url.path == f"/v1/{secret}"
    assert summary["authority_lookup_requests"] == 1
    assert summary["market_page_requests"] == 1
    summary_text = json.dumps(summary)
    assert secret not in summary_text
    assert subdomain_secret not in summary_text
    assert raw_url not in summary_text
    assert secret not in caplog.text
    assert subdomain_secret not in caplog.text
    assert raw_url not in caplog.text
    db = Database(str(db_path))
    for row in db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
        table = str(row["name"]).replace('"', '""')
        for record in db.fetchall(f'SELECT * FROM "{table}"'):
            for value in tuple(record):
                if isinstance(value, (str, bytes)):
                    text = value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else value
                    assert secret not in text, (table, text)
                    assert subdomain_secret not in text, (table, text)
                    assert raw_url not in text, (table, text)
    stored = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    assert secret not in stored["payload_json"]
    assert subdomain_secret not in stored["payload_json"]
    payload = json.loads(stored["payload_json"])
    assert payload["raw"]["authority_evidence"]["endpoint"] == "configured_rpc"
    assert payload["raw"]["authority_evidence"]["source"] == "configured_rpc"
    assert payload["fields"]["mint_authority"]["endpoint"] == "configured_rpc"
    assert payload["raw"]["authority_evidence"]["status"] == "VERIFIED"



def _run_bounded_collector_with_statuses(statuses):
    from types import SimpleNamespace

    class StubScanner:
        provider = SimpleNamespace(synthetic=False, name="geckoterminal")

        def __init__(self, outcomes):
            self.outcomes = iter(outcomes)

        async def run_scan(self, *, trigger, now):
            return next(self.outcomes)

    outcomes = [
        SimpleNamespace(
            scan_id=f"scan-{index}",
            status=status,
            synthetic=False,
            provider="geckoterminal",
            started_at=FIXED_NOW,
            finished_at=FIXED_NOW,
            tokens_seen=0,
            passed=0,
            held=0,
            rejected=0,
            errors=errors,
            paper_results=[],
            coverage={},
        )
        for index, (status, errors) in enumerate(statuses)
    ]
    collector = BoundedCollector(
        scanner=StubScanner(outcomes),
        max_scans=len(outcomes),
        interval_seconds=0,
        now_fn=lambda: FIXED_NOW,
    )
    return asyncio.run(collector.run())


def test_bounded_collection_reports_partial_without_counting_it_as_an_error():
    from memescope.collect import _collection_exit_code

    result = _run_bounded_collector_with_statuses([("COMPLETED_PARTIAL", [])])

    assert result["scans_completed"] == 0
    assert result["scans_partial"] == 1
    assert result["scans_with_errors"] == 0
    assert result["scans_failed"] == 0
    assert _collection_exit_code(result) == 1


def test_bounded_collection_partial_errors_and_failure_are_not_hidden_by_clean_scan():
    from memescope.collect import _collection_exit_code

    result = _run_bounded_collector_with_statuses(
        [
            ("COMPLETED", []),
            ("COMPLETED_PARTIAL_WITH_ERRORS", ["invalid pool data"]),
            ("FAILED", ["provider request failed"]),
        ]
    )

    assert result["scans_completed"] == 1
    assert result["scans_partial"] == 1
    assert result["scans_with_errors"] == 2
    assert result["scans_failed"] == 1
    assert _collection_exit_code(result) == 1


def test_bounded_collection_clean_scans_return_success():
    from memescope.collect import _collection_exit_code

    result = _run_bounded_collector_with_statuses([("COMPLETED", []), ("COMPLETED", [])])

    assert result["scans_completed"] == 2
    assert result["scans_partial"] == 0
    assert result["scans_with_errors"] == 0
    assert result["scans_failed"] == 0
    assert _collection_exit_code(result) == 0