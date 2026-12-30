from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from memescope.solana_holders import (
    HolderConcentrationFetch,
    HolderReconciliationError,
    SolanaRpcHolderConcentrationSource,
    base58_decode_pubkey,
    parse_token_account,
)
from memescope.solana_mint import SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID, base58_encode

MINT_BYTES = bytes(range(1, 33))
MINT = base58_encode(MINT_BYTES)


def token_account_bytes(
    owner: bytes,
    amount: int,
    *,
    state: int = 1,
    mint_bytes: bytes = MINT_BYTES,
    extension: tuple[int, bytes] | None = None,
    token_2022: bool = False,
) -> bytes:
    raw = bytearray(165)
    raw[:32] = mint_bytes
    raw[32:64] = owner
    raw[64:72] = int(amount).to_bytes(8, "little")
    raw[108] = state
    if token_2022 and extension is not None:
        extension_id, value = extension
        raw.append(2)  # Token-2022 AccountType::Account
        raw.extend(int(extension_id).to_bytes(2, "little"))
        raw.extend(len(value).to_bytes(2, "little"))
        raw.extend(value)
    return bytes(raw)


def rpc_supply(amount: str = "600", *, slot: int = 777, decimals: int = 6) -> dict:
    return {
        "jsonrpc": "2.0", "id": 73,
        "result": {"context": {"slot": slot}, "value": {"amount": amount, "decimals": decimals}},
    }


def rpc_accounts(entries: list[tuple[str, bytes]], *, slot: int = 777) -> dict:
    values = []
    for address, data in entries:
        values.append({
            "pubkey": address,
            "account": {
                "lamports": 2_039_280,
                "owner": SPL_TOKEN_PROGRAM_ID,
                "executable": False,
                "data": [base64.b64encode(data).decode("ascii"), "base64"],
            },
        })
    return {"jsonrpc": "2.0", "id": 73, "result": {"context": {"slot": slot}, "value": values}}


def account_id(n: int) -> str:
    return base58_encode(n.to_bytes(32, "big"))


def make_balances() -> tuple[list[tuple[str, bytes]], int]:
    entries: list[tuple[str, bytes]] = []
    # Owner 1 controls two separate token accounts; owner aggregation is required.
    entries.append((account_id(101), token_account_bytes(b"\x01" * 32, 25)))
    entries.append((account_id(102), token_account_bytes(b"\x01" * 32, 25, state=2)))
    for idx in range(2, 13):
        entries.append((account_id(1000 + idx), token_account_bytes(bytes([idx]) * 32, 50)))
    entries.append((account_id(999), token_account_bytes(b"\x20" * 32, 0)))
    return entries, 600


def source_for(entries, *, supply="600", supply_slot=777, account_slot=777, decimals=6, max_accounts=50):
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append((body["method"], body["params"][1] if len(body["params"]) > 1 else {}))
        if body["method"] == "getTokenSupply":
            return httpx.Response(200, json=rpc_supply(supply, slot=supply_slot, decimals=decimals))
        assert body["method"] == "getProgramAccounts"
        return httpx.Response(200, json=rpc_accounts(entries, slot=account_slot))

    source = SolanaRpcHolderConcentrationSource(
        "https://rpc.example.invalid", transport=httpx.MockTransport(handler), max_accounts=max_accounts
    )
    return source, calls


def test_same_finalized_slot_and_exact_supply_group_by_owner_deduplicate_zero_and_frozen():
    entries, supply = make_balances()
    entries.append(entries[0])  # identical duplicate account pubkey is deduplicated
    source, calls = source_for(entries, supply=str(supply))
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))

    assert result.ok is True
    assert result.slot == 777
    assert result.supply_raw == 600
    assert result.account_count == 15
    assert result.unique_account_count == 14
    assert result.duplicate_pubkeys_deduplicated == 1
    assert result.zero_balance_count == 1
    assert result.frozen_account_count == 1
    assert result.positive_owner_count == 12
    assert result.value_pct == pytest.approx((500 / 600) * 100)
    assert [method for method, _ in calls] == ["getTokenSupply", "getProgramAccounts"]
    options = calls[1][1]
    assert options["commitment"] == "finalized"
    assert options["withContext"] is True
    assert options["minContextSlot"] == 777
    assert options["filters"] == [{"memcmp": {"offset": 0, "bytes": MINT}}]


def test_different_finalized_slots_are_unknown_even_if_min_context_slot_is_satisfied():
    entries, _ = make_balances()
    source, _ = source_for(entries, supply="600", supply_slot=777, account_slot=778)
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.ok is False
    assert result.error == "FINALIZED_CONTEXT_SLOT_MISMATCH"
    assert result.value_pct is None


def test_missing_or_malformed_account_list_fails_closed():
    calls = {"count": 0}

    def two_step(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls["count"] += 1
        if body["method"] == "getTokenSupply":
            return httpx.Response(200, json=rpc_supply("600"))
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": 73,
            "result": {"context": {"slot": 777}, "value": {"not_accounts": []}},
        })

    source = SolanaRpcHolderConcentrationSource(
        "https://rpc.example.invalid", transport=httpx.MockTransport(two_step)
    )
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert calls["count"] == 2
    assert result.error == "RPC_INVALID_ACCOUNT_LIST"


def test_raw_supply_mismatch_and_truncated_accounts_fail_closed():
    entries, _ = make_balances()
    source, _ = source_for(entries, supply="601")
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.error == "RAW_BALANCE_SUPPLY_MISMATCH"
    assert result.value_pct is None

    truncated = entries[:-2]
    source, _ = source_for(truncated, supply="600")
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.error == "RAW_BALANCE_SUPPLY_MISMATCH"


def test_conflicting_duplicate_pubkey_is_rejected():
    entries, _ = make_balances()
    original = entries[0]
    entries.append((original[0], token_account_bytes(b"\x01" * 32, 26)))
    source, _ = source_for(entries, supply="600")
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.error == "DUPLICATE_ACCOUNT_CONFLICT"
    assert result.value_pct is None


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"jsonrpc": "1.0", "id": 73, "result": {}},
        {"jsonrpc": "2.0", "id": 74, "result": {}},
        {"jsonrpc": "2.0", "id": 73, "error": {"code": -32000, "message": "provider error"}},
        {"jsonrpc": "2.0", "id": 73, "result": {"value": {"amount": "1", "decimals": 6}}},
        {"jsonrpc": "2.0", "id": 73, "result": {"context": {"slot": True}, "value": {"amount": "1", "decimals": 6}}},
        {"jsonrpc": "2.0", "id": 73, "result": {"context": {"slot": 777}, "value": {"amount": 1, "decimals": 6}}},
    ],
)
def test_malformed_jsonrpc_supply_response_fails_closed(bad_payload):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bad_payload)

    source = SolanaRpcHolderConcentrationSource(
        "https://rpc.example.invalid", transport=httpx.MockTransport(handler)
    )
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.ok is False
    assert result.requests_used == 1
    assert result.value_pct is None


def test_invalid_decimals_and_account_cap_fail_closed():
    entries, _ = make_balances()
    source, _ = source_for(entries, supply="600", decimals=7)
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.error == "MINT_SUPPLY_DECIMALS_MISMATCH"

    source, _ = source_for(entries, supply="600", max_accounts=2)
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.error == "RPC_ACCOUNT_LIST_EXCEEDS_SAFE_CAP"


def test_timeout_and_rpc_error_are_unknown_without_retry():
    calls = {"count": 0}

    def timeout_handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise httpx.ReadTimeout("timed out")

    source = SolanaRpcHolderConcentrationSource(
        "https://rpc.example.invalid", transport=httpx.MockTransport(timeout_handler)
    )
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.error == "RPC_NETWORK_ERROR:ReadTimeout"
    assert result.requests_used == 1
    assert calls["count"] == 1


def test_no_auth_headers_and_no_live_endpoint_are_used():
    entries, _ = make_balances()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content)
        return httpx.Response(200, json=(rpc_supply("600") if body["method"] == "getTokenSupply" else rpc_accounts(entries)))

    source = SolanaRpcHolderConcentrationSource(
        "https://rpc.example.invalid", transport=httpx.MockTransport(handler)
    )
    result = asyncio.run(source.get_top10_concentration(MINT, SPL_TOKEN_PROGRAM_ID, 6))
    assert result.ok is True
    assert all(request.url.host == "rpc.example.invalid" for request in calls)
    assert all("authorization" not in request.headers for request in calls)
    assert all("x-api-key" not in request.headers for request in calls)


def test_token_2022_accepts_metadata_mint_scope_and_immutable_owner_account_only():
    owner = b"\x11" * 32
    raw = token_account_bytes(owner, 5, token_2022=True, extension=(7, b""))
    parsed = parse_token_account(
        account_id(123), TOKEN_2022_PROGRAM_ID, raw,
        mint_address=MINT, expected_program=TOKEN_2022_PROGRAM_ID,
    )
    assert parsed.raw_amount == 5
    assert parsed.extension_type_ids == (7,)

    for extension_id in (2, 5, 17, 65000):
        unsupported = token_account_bytes(owner, 5, token_2022=True, extension=(extension_id, b"x"))
        with pytest.raises(HolderReconciliationError, match="UNSUPPORTED_ACCOUNT_EXTENSION"):
            parse_token_account(
                account_id(124), TOKEN_2022_PROGRAM_ID, unsupported,
                mint_address=MINT, expected_program=TOKEN_2022_PROGRAM_ID,
            )


def test_malformed_account_state_mint_program_and_wrapped_sol_fail_closed():
    with pytest.raises(HolderReconciliationError, match="TOKEN_ACCOUNT_NOT_INITIALIZED"):
        parse_token_account(
            account_id(1), SPL_TOKEN_PROGRAM_ID, token_account_bytes(b"\x01" * 32, 1, state=0),
            mint_address=MINT, expected_program=SPL_TOKEN_PROGRAM_ID,
        )
    with pytest.raises(HolderReconciliationError, match="TOKEN_ACCOUNT_MINT_MISMATCH"):
        parse_token_account(
            account_id(2), SPL_TOKEN_PROGRAM_ID,
            token_account_bytes(b"\x01" * 32, 1, mint_bytes=b"\x02" * 32),
            mint_address=MINT, expected_program=SPL_TOKEN_PROGRAM_ID,
        )
    with pytest.raises(HolderReconciliationError, match="TOKEN_ACCOUNT_PROGRAM_MISMATCH"):
        parse_token_account(
            account_id(3), TOKEN_2022_PROGRAM_ID, token_account_bytes(b"\x01" * 32, 1),
            mint_address=MINT, expected_program=SPL_TOKEN_PROGRAM_ID,
        )
    source, _ = source_for([], supply="1")
    result = asyncio.run(source.get_top10_concentration(
        "So11111111111111111111111111111111111111112", SPL_TOKEN_PROGRAM_ID, 9
    ))
    assert result.error == "WRAPPED_SOL_NATIVE_MINT_UNSUPPORTED"


def test_pubkey_decoder_rejects_noncanonical_or_wrong_length():
    with pytest.raises(HolderReconciliationError):
        base58_decode_pubkey("not a pubkey")
    with pytest.raises(HolderReconciliationError):
        base58_decode_pubkey("1111")


class _LiveFixtureProvider:
    name = "holder_rpc_fixture"
    synthetic = False

    def __init__(self, snapshot):
        self.snapshot = snapshot

    async def fetch(self, chain, limit, now):
        from memescope.providers.base import ProviderBatch

        return ProviderBatch(
            snapshots=[self.snapshot], errors=[], source=self.name, synthetic=False, requests_used=1
        )


class _MintFetchFixture:
    def __init__(self, mint_address: str):
        from datetime import timezone
        from memescope.solana_mint import MintAccountFetch

        raw = bytearray(82)
        raw[44] = 6
        raw[45] = 1
        self.fetch = MintAccountFetch(
            mint_address=mint_address,
            source="configured_rpc",
            endpoint="configured_rpc",
            observed_at=__import__("tests.helpers", fromlist=["FIXED_NOW"]).FIXED_NOW,
            owner_program=SPL_TOKEN_PROGRAM_ID,
            data=bytes(raw),
            slot=100,
        )

    async def get_account_info(self, mint_address, now):
        return self.fetch


class _HolderFetchFixture:
    timeout_seconds = 1.0

    def __init__(self, *, succeeds: bool):
        self.succeeds = succeeds
        self.calls = []

    async def get_top10_concentration(self, mint_address, owner_program, decimals, now):
        self.calls.append((mint_address, owner_program, decimals))
        return HolderConcentrationFetch(
            mint_address=mint_address,
            source="configured_rpc",
            endpoint="configured_rpc",
            observed_at=now,
            owner_program=owner_program,
            slot=777 if self.succeeds else 778,
            supply_raw=1000,
            decimals=decimals,
            value_pct=25.0 if self.succeeds else None,
            account_count=3,
            unique_account_count=3,
            positive_account_count=2,
            positive_owner_count=2,
            zero_balance_count=1,
            frozen_account_count=1,
            raw_hash="b" * 64 if self.succeeds else None,
            error=None if self.succeeds else "FINALIZED_CONTEXT_SLOT_MISMATCH",
            requests_used=2,
        )


def _run_scanner_holder_fixture(config, *, succeeds: bool):
    from memescope.config import MintAuthorityRpcConfig
    from memescope.db import Database
    from memescope.models import TokenSnapshot
    from memescope.paper import PaperEngine
    from memescope.providers.demo import build_demo_snapshots
    from memescope.risk import RiskEngine
    from memescope.scanner import Scanner
    from tests.helpers import FIXED_NOW, by_symbol, clone

    snapshot = clone(by_symbol(build_demo_snapshots(now=FIXED_NOW), "SYN-NOHOLDER"))
    snapshot.synthetic = False
    snapshot.fields.pop("top10_holder_pct", None)
    for field in snapshot.fields.values():
        field.synthetic = False
    config.mint_authority_rpc = MintAuthorityRpcConfig(
        enabled=True,
        url="https://rpc.example.invalid",
        holder_concentration_enabled=True,
    )
    db = Database(":memory:")
    paper = PaperEngine(db, config)
    paper.ensure_portfolio(FIXED_NOW)
    holder_source = _HolderFetchFixture(succeeds=succeeds)
    scanner = Scanner(
        db=db,
        config=config,
        provider=_LiveFixtureProvider(snapshot),
        risk=RiskEngine(config),
        paper=paper,
        mint_account_source=_MintFetchFixture(snapshot.token_address),
        solana_holder_source=holder_source,
    )
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    row = db.fetchone("SELECT payload_json FROM snapshots WHERE scan_id = ? ORDER BY id DESC LIMIT 1", (outcome.scan_id,))
    stored = TokenSnapshot.model_validate(json.loads(row["payload_json"]))
    return outcome, stored, paper, holder_source


def test_scanner_persists_verified_holder_evidence_before_risk_assessment(config):
    outcome, stored, paper, holder_source = _run_scanner_holder_fixture(config, succeeds=True)
    assert len(holder_source.calls) == 1
    assert stored.fields["top10_holder_pct"].value == 25.0
    assert stored.fields["top10_holder_pct"].verified is True
    assert stored.fields["top10_holder_pct"].source == "configured_rpc"
    assert stored.raw["holder_concentration_evidence"]["status"] == "VERIFIED"
    assert stored.raw["holder_concentration_evidence"]["slot"] == 777
    assert outcome.coverage["solana_holder_rpc"]["rpc_requests"] == 2
    assert outcome.coverage["solana_holder_rpc"]["slot_policy"] == "EXACT_EQUAL_CONTEXT_SLOTS_ONLY"
    assert paper.reconcile()["ok"] is True


def test_scanner_slot_mismatch_stays_unknown_and_does_not_create_position(config):
    outcome, stored, paper, holder_source = _run_scanner_holder_fixture(config, succeeds=False)
    assert len(holder_source.calls) == 1
    assert "top10_holder_pct" not in stored.fields
    assert stored.raw["holder_concentration_evidence"]["status"] == "UNKNOWN_HOLD"
    assert stored.raw["holder_concentration_evidence"]["error"] == "FINALIZED_CONTEXT_SLOT_MISMATCH"
    assert outcome.coverage["solana_holder_rpc"]["failures"]
    assert paper.get_open_position() is None
    assert paper.reconcile()["ok"] is True
