from __future__ import annotations

import asyncio
import base64
import json
from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError

from memescope.config import SolanaRpcConfig
from memescope.db import Database, json_dumps
from memescope.models import TokenSnapshot, to_iso
from memescope.paper import PaperEngine
from memescope.providers.base import ProviderBatch
from memescope.providers.demo import build_demo_snapshots
from memescope.risk import RiskEngine
from memescope.scanner import Scanner
from memescope.solana_mint import (
    DEFAULT_RPC_SOURCE_NAME,
    SPL_TOKEN_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    MintAccountParseError,
    MintAccountFetch,
    SolanaRpcGetAccountInfoSource,
    base58_encode,
    parse_spl_mint_account,
)
from tests.helpers import FIXED_NOW, by_symbol, clone


def _option(pubkey: bytes | None) -> bytes:
    if pubkey is None:
        return (0).to_bytes(4, "little") + b"\x00" * 32
    return (1).to_bytes(4, "little") + pubkey


def mint_account_bytes(
    *,
    mint_authority: bytes | None = None,
    freeze_authority: bytes | None = None,
    initialized: int = 1,
    supply: int = 1_000_000,
    decimals: int = 6,
    extra: bytes = b"",
) -> bytes:
    return (
        _option(mint_authority)
        + int(supply).to_bytes(8, "little")
        + bytes([decimals, initialized])
        + _option(freeze_authority)
        + extra
    )


def _good_without_authorities() -> TokenSnapshot:
    snapshot = clone(by_symbol(build_demo_snapshots(now=FIXED_NOW), "SYN-GOOD"))
    snapshot.fields.pop("mint_authority", None)
    snapshot.fields.pop("freeze_authority", None)
    return snapshot


def _hold_without_authorities(tag: str = "Other") -> TokenSnapshot:
    snapshot = clone(by_symbol(build_demo_snapshots(now=FIXED_NOW), "SYN-NOHOLDER"))
    snapshot.symbol = f"SYN-{tag}"
    snapshot.name = f"Fixture {tag}"
    snapshot.token_address = snapshot.token_address[:-1] + ("2" if tag == "Other" else "3")
    snapshot.pair_address = snapshot.pair_address[:-1] + ("4" if tag == "Other" else "5")
    for field in snapshot.fields.values():
        field.token_address = None
        field.pair_address = None
    snapshot.fields.pop("mint_authority", None)
    snapshot.fields.pop("freeze_authority", None)
    return snapshot


def _usage_field(snapshot: TokenSnapshot, name: str):
    return snapshot.fields.get(name)


def test_parse_spl_mint_account_authority_states_and_layout():
    mint_key = bytes(range(1, 33))
    freeze_key = bytes(range(33, 65))
    raw = mint_account_bytes(mint_authority=mint_key, freeze_authority=freeze_key)
    parsed = parse_spl_mint_account(raw, SPL_TOKEN_PROGRAM_ID)
    assert parsed.owner_program == SPL_TOKEN_PROGRAM_ID
    assert parsed.mint_authority == base58_encode(mint_key)
    assert parsed.freeze_authority == base58_encode(freeze_key)
    assert parsed.is_initialized is True
    assert parsed.has_unreviewed_extensions is False
    assert parsed.extension_bytes == 0
    assert parsed.supply == 1_000_000
    assert parsed.decimals == 6

    revoked = parse_spl_mint_account(
        mint_account_bytes(mint_authority=None, freeze_authority=freeze_key),
        SPL_TOKEN_PROGRAM_ID,
    )
    assert revoked.mint_authority is None
    assert revoked.freeze_authority == base58_encode(freeze_key)

    token2022_base = parse_spl_mint_account(
        mint_account_bytes(mint_authority=None, freeze_authority=None),
        TOKEN_2022_PROGRAM_ID,
    )
    assert token2022_base.has_unreviewed_extensions is False
    token2022_ext = parse_spl_mint_account(
        mint_account_bytes(mint_authority=mint_key, freeze_authority=None, extra=b"\x01\x02\x03"),
        TOKEN_2022_PROGRAM_ID,
    )
    assert token2022_ext.has_unreviewed_extensions is True
    assert token2022_ext.extension_bytes == 3


@pytest.mark.parametrize(
    ("data", "owner", "message"),
    [
        (mint_account_bytes(extra=b"\x00"), SPL_TOKEN_PROGRAM_ID, "INVALID_SPL_MINT_ACCOUNT_LENGTH"),
        (b"\x00" * 81, SPL_TOKEN_PROGRAM_ID, "MINT_ACCOUNT_TOO_SHORT"),
        (mint_account_bytes(), "11111111111111111111111111111111", "UNSUPPORTED_OWNER_PROGRAM"),
        (mint_account_bytes(initialized=2), SPL_TOKEN_PROGRAM_ID, "INVALID_INITIALIZED_FLAG"),
    ],
)
def test_parse_spl_mint_account_rejects_wrong_owner_or_layout(data, owner, message):
    with pytest.raises(MintAccountParseError, match=message):
        parse_spl_mint_account(data, owner)


def test_parse_spl_mint_account_validates_option_tags_and_consistency():
    bad_tag = bytearray(mint_account_bytes())
    bad_tag[0:4] = (2).to_bytes(4, "little")
    with pytest.raises(MintAccountParseError, match="INVALID_MINT_AUTHORITY_OPTION_TAG"):
        parse_spl_mint_account(bytes(bad_tag), SPL_TOKEN_PROGRAM_ID)

    nonzero_none = bytearray(mint_account_bytes())
    nonzero_none[4:36] = b"\x01" * 32
    with pytest.raises(MintAccountParseError, match="INCONSISTENT_MINT_AUTHORITY_OPTION_PUBKEY"):
        parse_spl_mint_account(bytes(nonzero_none), SPL_TOKEN_PROGRAM_ID)

    zero_some = bytearray(mint_account_bytes())
    zero_some[0:4] = (1).to_bytes(4, "little")
    zero_some[4:36] = b"\x00" * 32
    with pytest.raises(MintAccountParseError, match="ZERO_MINT_AUTHORITY_PUBKEY"):
        parse_spl_mint_account(bytes(zero_some), SPL_TOKEN_PROGRAM_ID)


def test_rpc_config_requires_explicit_url_only_when_enabled():
    disabled = SolanaRpcConfig()
    assert disabled.enabled is False
    assert disabled.url == ""
    with pytest.raises(ValidationError, match="explicit solana_rpc.url"):
        SolanaRpcConfig(enabled=True)
    with pytest.raises(ValidationError, match="https"):
        SolanaRpcConfig(enabled=True, url="http://rpc.example.invalid")
    with pytest.raises(ValidationError, match="userinfo"):
        SolanaRpcConfig(enabled=True, url="https://user:secret@rpc.example.invalid")
    enabled = SolanaRpcConfig(enabled=True, url="https://rpc.example.invalid")
    assert enabled.url == "https://rpc.example.invalid"
    with pytest.raises(ValueError, match="explicitly configured"):
        SolanaRpcGetAccountInfoSource("")


def test_rpc_get_account_info_is_single_readonly_request_without_auth():
    account_data = mint_account_bytes(mint_authority=None, freeze_authority=None)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content.decode("utf-8"))
        assert body["method"] == "getAccountInfo"
        assert body["params"][0] == "MintAddress111111111111111111111111111111111"
        assert body["params"][1] == {"encoding": "base64"}
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "context": {"slot": 12345},
                    "value": {
                        "owner": SPL_TOKEN_PROGRAM_ID,
                        "data": [base64.b64encode(account_data).decode("ascii"), "base64"],
                    },
                },
            },
        )

    source = SolanaRpcGetAccountInfoSource(
        "https://rpc.example.invalid",
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(
        source.get_account_info("MintAddress111111111111111111111111111111111", FIXED_NOW)
    )
    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST"
    assert request.url.scheme == "https"
    assert request.url.host == "rpc.example.invalid"
    assert "authorization" not in request.headers
    assert "x-api-key" not in request.headers
    assert "x-cg-demo-api-key" not in request.headers
    assert result.error is None
    assert result.owner_program == SPL_TOKEN_PROGRAM_ID
    assert result.data == account_data
    assert result.slot == 12345
    assert result.source == DEFAULT_RPC_SOURCE_NAME
    assert result.observed_at == FIXED_NOW


@pytest.mark.parametrize(
    ("response", "expected_error"),
    [
        (httpx.Response(429, headers={"Retry-After": "1"}, text="rate limited"), "RPC_HTTP_429"),
        (httpx.Response(200, text="{not-json"), "RPC_MALFORMED_JSON"),
        (
            httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}}),
            "RPC_ERROR:-32000:boom",
        ),
        (
            httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"context": {"slot": 1}, "value": None}}),
            "ACCOUNT_NOT_FOUND",
        ),
        (
            httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "context": {"slot": 1},
                        "value": {"owner": SPL_TOKEN_PROGRAM_ID, "data": ["not-base64!!", "base64"]},
                    },
                },
            ),
            "RPC_INVALID_BASE64",
        ),
    ],
)
def test_rpc_errors_do_not_retry(response, expected_error):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return response

    source = SolanaRpcGetAccountInfoSource(
        "https://rpc.example.invalid",
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(source.get_account_info("MintAddress111111111111111111111111111111111", FIXED_NOW))
    assert calls["count"] == 1
    assert result.error == expected_error
    assert result.data is None


def test_rpc_network_error_is_reported_without_retry():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise httpx.ReadTimeout("timeout", request=request)

    source = SolanaRpcGetAccountInfoSource(
        "https://rpc.example.invalid",
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(source.get_account_info("MintAddress111111111111111111111111111111111", FIXED_NOW))
    assert calls["count"] == 1
    assert result.error == "RPC_NETWORK_ERROR:ReadTimeout"


class _FakeMintSource:
    name = "fake_getAccountInfo"
    synthetic = False

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, object]] = []

    async def get_account_info(self, mint_address, now):
        self.calls.append((mint_address, now))
        result = self.handler(mint_address, now)
        if isinstance(result, MintAccountFetch):
            return result
        return MintAccountFetch(
            mint_address=mint_address,
            source=self.name,
            endpoint="https://rpc.example.invalid",
            observed_at=now,
            **result,
        )


class _FixtureRefreshProvider:
    name = "mint_fixture_synthetic"
    synthetic = True
    planned_requests = 1

    def __init__(self, fetch_results, refresh_results):
        self.fetch_results = list(fetch_results)
        self.refresh_results = list(refresh_results)
        self.calls: list[tuple] = []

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
        )

    async def refresh_pools(self, chain, pool_addresses, now, *, request_budget):
        self.calls.append(("refresh", list(pool_addresses), now, request_budget))
        result = self.refresh_results.pop(0)
        if callable(result):
            result = result(now)
        return ProviderBatch(
            snapshots=list(result.snapshots),
            errors=list(result.errors),
            source=self.name,
            synthetic=True,
            requests_used=1,
        )


def _build_scanner(config, provider, source):
    db = Database(":memory:")
    paper = PaperEngine(db, config)
    paper.ensure_portfolio(FIXED_NOW)
    scanner = Scanner(
        db=db,
        config=config,
        provider=provider,
        risk=RiskEngine(config),
        paper=paper,
        mint_account_source=source,
    )
    return db, paper, scanner


def test_fresh_snapshot_wires_verified_spl_authorities_with_provenance(config):
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )
    data = mint_account_bytes(mint_authority=None, freeze_authority=None)
    source = _FakeMintSource(
        lambda address, now: {
            "owner_program": SPL_TOKEN_PROGRAM_ID,
            "data": data,
            "slot": 777,
        }
    )
    db, paper, scanner = _build_scanner(config, provider, source)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED"
    assert outcome.passed == 1
    assert len(source.calls) == 1
    row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored = TokenSnapshot.model_validate(json.loads(row["payload_json"]))
    assert stored.fields["mint_authority"].value == "revoked"
    assert stored.fields["freeze_authority"].value == "revoked"
    assert stored.fields["mint_authority"].verified is True
    assert stored.fields["mint_authority"].source == "fake_getAccountInfo"
    assert stored.fields["mint_authority"].observed_at == FIXED_NOW
    assert stored.raw["authority_evidence"]["status"] == "VERIFIED"
    assert stored.raw["authority_evidence"]["owner_program"] == SPL_TOKEN_PROGRAM_ID
    assert stored.raw["authority_evidence"]["slot"] == 777
    assert stored.raw["authority_evidence"]["mint_authority"] is None
    assert stored.raw["authority_evidence"]["account_data_sha256"]
    decision = db.fetchone("SELECT label, reasons_json FROM assessments ORDER BY id DESC LIMIT 1")
    assert decision["label"] == "PAPER_BUY_CANDIDATE"
    assert "AUTHORITIES_REVOKED" in json.loads(decision["reasons_json"])
    assert paper.get_open_position() is not None


def test_fresh_snapshot_rpc_error_stays_hold_without_paper_position(config):
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )
    source = _FakeMintSource(
        lambda address, now: {"error": "RPC_HTTP_503", "http_status": 503}
    )
    db, paper, scanner = _build_scanner(config, provider, source)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED"
    assert outcome.held == 1
    row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored = TokenSnapshot.model_validate(json.loads(row["payload_json"]))
    assert "mint_authority" not in stored.fields
    assert "freeze_authority" not in stored.fields
    assert stored.raw["authority_evidence"]["status"] == "RPC_ERROR"
    assert stored.raw["authority_evidence"]["error"] == "RPC_HTTP_503"
    assessment = db.fetchone("SELECT label, missing_critical_json FROM assessments")
    assert assessment["label"] == "HOLD_INSUFFICIENT_DATA"
    missing = json.loads(assessment["missing_critical_json"])
    assert "mint_authority" in missing
    assert "freeze_authority" in missing
    assert paper.get_open_position() is None


def test_token2022_unreviewed_extension_remains_hold_and_names_extension(config):
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )
    data = mint_account_bytes(
        mint_authority=None,
        freeze_authority=None,
        extra=b"\x01\x02\x03\x04",
    )
    source = _FakeMintSource(
        lambda address, now: {
            "owner_program": TOKEN_2022_PROGRAM_ID,
            "data": data,
            "slot": 9,
        }
    )
    db, paper, scanner = _build_scanner(config, provider, source)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.status == "COMPLETED"
    assert outcome.held == 1
    row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored = TokenSnapshot.model_validate(json.loads(row["payload_json"]))
    assert stored.fields["mint_authority"].value == "revoked"
    assert stored.fields["mint_authority"].verified is False
    assert stored.fields["freeze_authority"].verified is False
    assert stored.raw["authority_evidence"]["status"] == "UNVERIFIED_TOKEN_2022_EXTENSION"
    assert stored.raw["authority_evidence"]["has_unreviewed_extensions"] is True
    assert "TOKEN_2022_UNREVIEWED_TLV_EXTENSION" in stored.fields["mint_authority"].note
    assessment = db.fetchone("SELECT label, reasons_json FROM assessments")
    reasons = json.loads(assessment["reasons_json"])
    assert assessment["label"] == "HOLD_INSUFFICIENT_DATA"
    assert "MINT_AUTHORITY_UNVERIFIED" in reasons
    assert paper.get_open_position() is None


def test_active_spl_authorities_reject_with_explicit_reason(config):
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )
    data = mint_account_bytes(
        mint_authority=bytes(range(1, 33)),
        freeze_authority=bytes(range(33, 65)),
    )
    source = _FakeMintSource(
        lambda address, now: {"owner_program": SPL_TOKEN_PROGRAM_ID, "data": data}
    )
    db, paper, scanner = _build_scanner(config, provider, source)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.rejected == 1
    assessment = db.fetchone("SELECT label, reasons_json FROM assessments")
    reasons = json.loads(assessment["reasons_json"])
    assert assessment["label"] == "REJECT"
    assert "MINT_AUTHORITY_ACTIVE" in reasons
    assert "FREEZE_AUTHORITY_ACTIVE" in reasons
    assert paper.get_open_position() is None


def test_pending_refresh_updates_authority_evidence_and_preserves_old_snapshot(config):
    config.app.max_tokens_per_scan = 1
    hold = _hold_without_authorities("Other")
    good = _good_without_authorities()
    other = _hold_without_authorities("New")
    provider = _FixtureRefreshProvider(
        [
            ProviderBatch(snapshots=[hold, good], errors=[], source="fixture", synthetic=True, requests_used=1),
            ProviderBatch(snapshots=[other], errors=[], source="fixture", synthetic=True, requests_used=1),
        ],
        [
            ProviderBatch(
                snapshots=[good.model_copy(deep=True)],
                errors=[],
                source="fixture",
                synthetic=True,
                requests_used=1,
            )
        ],
    )

    def source_handler(address, now):
        if now == FIXED_NOW:
            return {
                "owner_program": SPL_TOKEN_PROGRAM_ID,
                "data": mint_account_bytes(mint_authority=None, freeze_authority=None),
                "slot": 1,
            }
        return {
            "owner_program": SPL_TOKEN_PROGRAM_ID,
            "data": mint_account_bytes(
                mint_authority=bytes(range(1, 33)),
                freeze_authority=bytes(range(33, 65)),
            ),
            "slot": 2,
        }

    source = _FakeMintSource(source_handler)
    db, paper, scanner = _build_scanner(config, provider, source)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.coverage["evaluated"] == 1
    assert first.coverage["evaluated_pool_ids"] == [hold.pair_key]
    old_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, good.pair_address),
    )
    assert old_row is not None
    old_stored = TokenSnapshot.model_validate(json.loads(old_row["payload_json"]))
    assert old_stored.fields["mint_authority"].value == "revoked"

    second_time = FIXED_NOW + timedelta(seconds=200)
    second = asyncio.run(scanner.run_scan(now=second_time))
    assert second.coverage["refreshed_pool_ids"] == [good.pair_key]
    assert any(item[0] == "refresh" for item in provider.calls)
    new_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good.pair_address),
    )
    assert new_row is not None
    assert int(new_row["id"]) != int(old_row["id"])
    new_stored = TokenSnapshot.model_validate(json.loads(new_row["payload_json"]))
    assert new_stored.fields["mint_authority"].value == "active"
    assert new_stored.fields["mint_authority"].verified is True
    assert new_stored.fields["mint_authority"].observed_at == second_time
    assert new_stored.raw["authority_evidence"]["status"] == "VERIFIED"
    assert new_stored.raw["authority_evidence"]["slot"] == 2
    old_after = db.fetchone("SELECT * FROM snapshots WHERE id = ?", (int(old_row["id"]),))
    assert old_after["payload_json"] == old_row["payload_json"]
    assessment = db.fetchone(
        "SELECT label, reasons_json FROM assessments WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good.pair_address),
    )
    assert assessment["label"] == "REJECT"
    assert "MINT_AUTHORITY_ACTIVE" in json.loads(assessment["reasons_json"])
    assert paper.get_open_position() is None


def test_fallback_path_with_rpc_error_marks_authority_unverified_and_fails_closed(config):
    config.app.max_tokens_per_scan = 1
    hold = _hold_without_authorities("Other")
    good = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [
            ProviderBatch(snapshots=[hold, good], errors=[], source="fixture", synthetic=True, requests_used=1),
            ProviderBatch(
                snapshots=[hold.model_copy(deep=True)],
                errors=[],
                source="fixture",
                synthetic=True,
                requests_used=1,
            ),
        ],
        [
            ProviderBatch(
                snapshots=[],
                errors=["POOL_REFRESH_HTTP_503_AFTER_1_ATTEMPTS"],
                source="fixture",
                synthetic=True,
                requests_used=1,
            )
        ],
    )

    def source_handler(address, now):
        if now == FIXED_NOW:
            return {
                "owner_program": SPL_TOKEN_PROGRAM_ID,
                "data": mint_account_bytes(mint_authority=None, freeze_authority=None),
                "slot": 1,
            }
        return {"error": "RPC_HTTP_429", "http_status": 429}

    source = _FakeMintSource(source_handler)
    db, paper, scanner = _build_scanner(config, provider, source)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.coverage["evaluated_pool_ids"] == [hold.pair_key]
    old_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, good.pair_address),
    )
    old_stored = TokenSnapshot.model_validate(json.loads(old_row["payload_json"]))
    assert old_stored.fields["mint_authority"].verified is True

    second_time = FIXED_NOW + timedelta(seconds=30)
    second = asyncio.run(scanner.run_scan(now=second_time))
    assert good.pair_key in second.coverage["evaluated_pool_ids"]
    assert "PENDING_REFRESH_FAILURES" in second.coverage["partial_reasons"]
    new_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good.pair_address),
    )
    new_stored = TokenSnapshot.model_validate(json.loads(new_row["payload_json"]))
    assert new_stored.fields["mint_authority"].verified is False
    assert new_stored.fields["freeze_authority"].verified is False
    assert new_stored.raw["authority_evidence"]["status"] == "RPC_ERROR"
    assert new_stored.raw["authority_evidence"]["error"] == "RPC_HTTP_429"
    assessment = db.fetchone(
        "SELECT label, reasons_json FROM assessments WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good.pair_address),
    )
    assert assessment["label"] == "HOLD_INSUFFICIENT_DATA"
    reasons = json.loads(assessment["reasons_json"])
    assert "PENDING_REFRESH_FAILED" in reasons
    assert "MINT_AUTHORITY_UNVERIFIED" in reasons
    assert paper.get_open_position() is None
