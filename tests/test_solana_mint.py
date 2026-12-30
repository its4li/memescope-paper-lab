from __future__ import annotations

import asyncio
import base64
import json
from datetime import timedelta

import httpx
import pytest
from pydantic import ValidationError

from memescope.config import MintAuthorityRpcConfig
from memescope.db import Database, json_dumps
from memescope.models import TokenSnapshot, to_iso
from memescope.paper import PaperEngine
from memescope.providers.base import ProviderBatch
from memescope.providers.demo import build_demo_snapshots
from memescope.risk import RiskEngine
from memescope.scanner import Scanner
from memescope.solana_mint import (
    DEFAULT_RPC_SOURCE_NAME,
    SAFE_RPC_ENDPOINT_LABEL,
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


def token2022_mint_account_bytes(
    *,
    extensions: tuple[tuple[int, bytes], ...] = (),
    mint_authority: bytes | None = None,
    freeze_authority: bytes | None = None,
) -> bytes:
    raw = bytearray(
        mint_account_bytes(
            mint_authority=mint_authority,
            freeze_authority=freeze_authority,
        )
    )
    raw.extend(b"\x00" * (165 - len(raw)))
    raw.append(1)  # Token-2022 AccountType::Mint
    for extension_type_id, value in extensions:
        raw.extend(int(extension_type_id).to_bytes(2, "little"))
        raw.extend(len(value).to_bytes(2, "little"))
        raw.extend(value)
    return bytes(raw)


def rpc_account_response(
    account_data: bytes,
    *,
    jsonrpc: str = "2.0",
    response_id=1,
    slot=12345,
    owner: str = SPL_TOKEN_PROGRAM_ID,
    executable: object = False,
    space: object = None,
    data_field: object = None,
    include_context: bool = True,
    include_value: bool = True,
) -> dict:
    account = {
        "owner": owner,
        "data": (
            data_field
            if data_field is not None
            else [base64.b64encode(account_data).decode("ascii"), "base64"]
        ),
        "executable": executable,
        "space": len(account_data) if space is None else space,
    }
    result = {}
    if include_context:
        result["context"] = {"slot": slot}
    if include_value:
        result["value"] = account
    return {"jsonrpc": jsonrpc, "id": response_id, "result": result}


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
        mint_account_bytes(mint_authority=None, freeze_authority=None), TOKEN_2022_PROGRAM_ID
    )
    assert token2022_base.has_unreviewed_extensions is False
    token2022_ext = parse_spl_mint_account(
        token2022_mint_account_bytes(
            mint_authority=mint_key,
            extensions=((12, b"\x42" * 32),),
        ),
        TOKEN_2022_PROGRAM_ID,
    )
    assert token2022_ext.has_unreviewed_extensions is True
    assert token2022_ext.extension_type_ids == (12,)
    assert token2022_ext.extension_types == ("PermanentDelegate",)
    assert token2022_ext.extension_bytes > 3


def test_token2022_metadata_extensions_allowlist_is_scoped_to_base_authorities():
    pointer = bytes(range(1, 65))
    token_metadata = b"metadata fixture; values intentionally not decoded"
    both = parse_spl_mint_account(
        token2022_mint_account_bytes(extensions=((18, pointer), (19, token_metadata))),
        TOKEN_2022_PROGRAM_ID,
    )
    assert both.extension_type_ids == (18, 19)
    assert both.extension_types == ("MetadataPointer", "TokenMetadata")
    assert both.has_unreviewed_extensions is False

    pointer_only = parse_spl_mint_account(
        token2022_mint_account_bytes(extensions=((18, pointer),)),
        TOKEN_2022_PROGRAM_ID,
    )
    assert pointer_only.has_unreviewed_extensions is False

    metadata_without_pointer = parse_spl_mint_account(
        token2022_mint_account_bytes(extensions=((19, token_metadata),)),
        TOKEN_2022_PROGRAM_ID,
    )
    assert metadata_without_pointer.has_unreviewed_extensions is True

    mixed_with_permanent_delegate = parse_spl_mint_account(
        token2022_mint_account_bytes(
            extensions=((18, pointer), (19, token_metadata), (12, b"D" * 32))
        ),
        TOKEN_2022_PROGRAM_ID,
    )
    assert mixed_with_permanent_delegate.has_unreviewed_extensions is True


def test_token2022_unknown_extension_type_is_reported_but_not_trusted():
    parsed = parse_spl_mint_account(
        token2022_mint_account_bytes(extensions=((65000, b"opaque"),)),
        TOKEN_2022_PROGRAM_ID,
    )
    assert parsed.extension_type_ids == (65000,)
    assert parsed.extension_types == ("UNKNOWN_EXTENSION_65000",)
    assert parsed.has_unreviewed_extensions is True


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (mint_account_bytes(extra=b"\x01"), "TOKEN_2022_EXTENSIONS_MISSING_ACCOUNT_TYPE"),
        (
            token2022_mint_account_bytes(extensions=((2, b"x"),)),
            "TOKEN_2022_NON_MINT_EXTENSION:2",
        ),
        (
            token2022_mint_account_bytes(extensions=((12, b"a"), (12, b"b"))),
            "TOKEN_2022_DUPLICATE_EXTENSION_TYPE:12",
        ),
        (
            token2022_mint_account_bytes(extensions=((18, b"short"),)),
            "TOKEN_2022_INVALID_METADATA_POINTER_LENGTH",
        ),
        (
            token2022_mint_account_bytes(extensions=((19, b""),)),
            "TOKEN_2022_INVALID_TOKEN_METADATA_LENGTH",
        ),
    ],
)
def test_token2022_rejects_invalid_or_non_mint_extension_layout(data, message):
    with pytest.raises(MintAccountParseError, match=message):
        parse_spl_mint_account(data, TOKEN_2022_PROGRAM_ID)


def test_token2022_rejects_wrong_account_type_and_truncated_tlv():
    wrong_type = bytearray(token2022_mint_account_bytes())
    wrong_type[165] = 2
    with pytest.raises(MintAccountParseError, match="TOKEN_2022_INVALID_ACCOUNT_TYPE:2"):
        parse_spl_mint_account(bytes(wrong_type), TOKEN_2022_PROGRAM_ID)

    truncated = token2022_mint_account_bytes() + b"\x0c\x00\x20\x00\x01"
    with pytest.raises(MintAccountParseError, match="TOKEN_2022_TRUNCATED_TLV_VALUE"):
        parse_spl_mint_account(truncated, TOKEN_2022_PROGRAM_ID)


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
    disabled = MintAuthorityRpcConfig()
    assert disabled.enabled is False
    assert disabled.url == ""
    with pytest.raises(ValidationError, match="explicit mint_authority_rpc.url"):
        MintAuthorityRpcConfig(enabled=True)
    with pytest.raises(ValidationError, match="https"):
        MintAuthorityRpcConfig(enabled=True, url="http://rpc.example.invalid")
    with pytest.raises(ValidationError, match="userinfo"):
        MintAuthorityRpcConfig(enabled=True, url="https://user:secret@rpc.example.invalid")
    with pytest.raises(ValidationError, match="query"):
        MintAuthorityRpcConfig(enabled=True, url="https://rpc.example.invalid?token=pathsecret")
    with pytest.raises(ValidationError, match="fragment"):
        MintAuthorityRpcConfig(enabled=True, url="https://rpc.example.invalid#pathsecret")
    enabled = MintAuthorityRpcConfig(enabled=True, url="https://rpc.example.invalid")
    assert enabled.url == "https://rpc.example.invalid"
    path_enabled = MintAuthorityRpcConfig(
        enabled=True, url="https://rpc.example.invalid/v1/provider-path"
    )
    assert path_enabled.url.endswith("/v1/provider-path")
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
        assert body["params"][1] == {"encoding": "base64", "commitment": "finalized"}
        return httpx.Response(200, json=rpc_account_response(account_data))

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
    assert result.endpoint == SAFE_RPC_ENDPOINT_LABEL
    assert result.endpoint == "configured_rpc"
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


def _invalid_rpc_payload(case: str) -> tuple[dict, bytes]:
    account_data = mint_account_bytes(mint_authority=None, freeze_authority=None)
    if case == "wrong_version":
        return rpc_account_response(account_data, jsonrpc="1.0"), account_data
    if case == "wrong_id":
        return rpc_account_response(account_data, response_id=2), account_data
    if case == "string_id":
        return rpc_account_response(account_data, response_id="1"), account_data
    if case == "missing_context":
        return rpc_account_response(account_data, include_context=False), account_data
    if case == "missing_slot":
        payload = rpc_account_response(account_data)
        payload["result"]["context"] = {}
        return payload, account_data
    if case == "negative_slot":
        return rpc_account_response(account_data, slot=-1), account_data
    if case == "bool_slot":
        return rpc_account_response(account_data, slot=True), account_data
    if case == "wrong_owner":
        return rpc_account_response(account_data, owner="11111111111111111111111111111111"), account_data
    if case == "bad_data_shape":
        return rpc_account_response(account_data, data_field="not-a-list"), account_data
    if case == "bad_base64":
        return rpc_account_response(account_data, data_field=["not-base64!!", "base64"]), account_data
    if case == "executable_true":
        return rpc_account_response(account_data, executable=True), account_data
    if case == "missing_executable":
        payload = rpc_account_response(account_data)
        payload["result"]["value"].pop("executable")
        return payload, account_data
    if case == "space_mismatch":
        return rpc_account_response(account_data, space=len(account_data) + 1), account_data
    if case == "missing_space":
        payload = rpc_account_response(account_data)
        payload["result"]["value"].pop("space")
        return payload, account_data
    if case == "missing_value":
        return rpc_account_response(account_data, include_value=False), account_data
    if case == "missing_result":
        payload = rpc_account_response(account_data)
        payload.pop("result")
        return payload, account_data
    raise AssertionError(case)


@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("wrong_version", "RPC_INVALID_JSONRPC_VERSION"),
        ("wrong_id", "RPC_ID_MISMATCH"),
        ("string_id", "RPC_ID_MISMATCH"),
        ("missing_context", "RPC_MISSING_CONTEXT"),
        ("missing_slot", "RPC_INVALID_SLOT"),
        ("negative_slot", "RPC_INVALID_SLOT"),
        ("bool_slot", "RPC_INVALID_SLOT"),
        ("wrong_owner", "RPC_UNSUPPORTED_OWNER_PROGRAM"),
        ("bad_data_shape", "RPC_INVALID_ACCOUNT_DATA"),
        ("bad_base64", "RPC_INVALID_BASE64"),
        ("executable_true", "RPC_ACCOUNT_EXECUTABLE"),
        ("missing_executable", "RPC_INVALID_EXECUTABLE"),
        ("space_mismatch", "RPC_SPACE_MISMATCH"),
        ("missing_space", "RPC_INVALID_SPACE"),
        ("missing_value", "RPC_MISSING_VALUE"),
        ("missing_result", "RPC_MISSING_RESULT"),
    ],
)
def test_rpc_response_validation_rejects_invalid_json_rpc_fields_without_trusting(
    case, expected_error
):
    payload, _ = _invalid_rpc_payload(case)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    source = SolanaRpcGetAccountInfoSource(
        "https://rpc.example.invalid",
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(
        source.get_account_info(
            "MintAddress111111111111111111111111111111111", FIXED_NOW
        )
    )
    assert result.error == expected_error
    assert result.data is None
    assert result.owner_program is None


@pytest.mark.parametrize(
    "case",
    [
        "wrong_version",
        "wrong_id",
        "missing_slot",
        "negative_slot",
        "executable_true",
        "space_mismatch",
        "wrong_owner",
    ],
)
def test_invalid_json_rpc_responses_remain_hold_and_never_verified_safe(config, case):
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )
    payload, _ = _invalid_rpc_payload(case)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    source = SolanaRpcGetAccountInfoSource(
        "https://rpc.example.invalid",
        transport=httpx.MockTransport(handler),
    )
    db, paper, scanner = _build_scanner(config, provider, source)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.held == 1
    assert outcome.passed == 0
    row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored = TokenSnapshot.model_validate(json.loads(row["payload_json"]))
    assert stored.raw["authority_evidence"]["status"] == "RPC_ERROR"
    assert stored.raw["authority_evidence"]["verified"] is False
    for name in ("mint_authority", "freeze_authority"):
        field = stored.fields.get(name)
        assert field is None or field.verified is False
    assessment = db.fetchone("SELECT label, missing_critical_json FROM assessments ORDER BY id DESC LIMIT 1")
    assert assessment["label"] == "HOLD_INSUFFICIENT_DATA"
    assert "mint_authority" in json.loads(assessment["missing_critical_json"])
    assert paper.get_open_position() is None


@pytest.mark.parametrize(
    ("raw_url", "secrets"),
    [
        ("https://fakehostsecret123.invalid", ("fakehostsecret123",)),
        ("https://fakesubsecret456.rpc.example.invalid", ("fakesubsecret456",)),
        ("https://rpc.example.invalid/v1/FAKEPATHSECRET789", ("FAKEPATHSECRET789",)),
        (
            "https://fakesubsecret456.rpc.example.invalid/v1/FAKEPATHSECRET789",
            ("fakesubsecret456", "FAKEPATHSECRET789"),
        ),
    ],
)
def test_rpc_url_secrets_never_reach_database_snapshots_or_logs(
    config, caplog, raw_url, secrets
):
    import logging

    config.mint_authority_rpc = MintAuthorityRpcConfig(enabled=True, url=raw_url)
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )
    account_data = mint_account_bytes(mint_authority=None, freeze_authority=None)
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return httpx.Response(200, json=rpc_account_response(account_data, slot=42))

    source = SolanaRpcGetAccountInfoSource(raw_url, transport=httpx.MockTransport(handler))
    assert source.url == raw_url
    assert source.endpoint == SAFE_RPC_ENDPOINT_LABEL
    assert source.name == "configured_rpc"
    for secret in secrets:
        assert secret not in repr(source)
    assert raw_url not in repr(source)
    db, paper, scanner = _build_scanner(config, provider, source)
    with caplog.at_level(logging.DEBUG):
        outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.passed == 1
    assert len(requests_seen) == 1
    assert str(requests_seen[0].url).startswith(raw_url)
    for secret in secrets:
        assert secret not in caplog.text
    assert raw_url not in caplog.text

    for row in db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
        table = str(row["name"])
        safe_table = table.replace('"', '""')
        for record in db.fetchall(f'SELECT * FROM "{safe_table}"'):
            for value in tuple(record):
                if isinstance(value, (str, bytes)):
                    text = value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else value
                    assert raw_url not in text, (table, text)
                    for secret in secrets:
                        assert secret not in text, (table, text)

    stored_row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored = TokenSnapshot.model_validate(json.loads(stored_row["payload_json"]))
    assert stored.fields["mint_authority"].endpoint == SAFE_RPC_ENDPOINT_LABEL
    assert stored.fields["mint_authority"].source == "configured_rpc"
    assert stored.raw["authority_evidence"]["endpoint"] == SAFE_RPC_ENDPOINT_LABEL
    assert stored.raw["authority_evidence"]["source"] == "configured_rpc"
    serialized = json.dumps(stored.serializable())
    assert raw_url not in serialized
    for secret in secrets:
        assert secret not in serialized
    assert paper.get_open_position() is not None


def test_rpc_error_message_with_url_path_does_not_leak_secret(config, caplog):
    import logging

    subdomain_secret = "FAKERPCERRORSUB4455"
    path_secret = "FAKERPCERRORPATH9090"
    userinfo_secret = "FAKERPCERRORUI1122"
    query_secret = "FAKERPCERRORQUERY3344"
    raw_url = f"https://{subdomain_secret}.rpc.example.invalid/v1/{path_secret}"
    config.mint_authority_rpc = MintAuthorityRpcConfig(enabled=True, url=raw_url)
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "error": {
                    "code": -32602,
                    "message": (
                        f"invalid request to https://user:{userinfo_secret}@"
                        f"{subdomain_secret}.rpc.example.invalid/v1/{path_secret}"
                        f"?token={query_secret} for {path_secret}"
                    ),
                },
            },
        )

    source = SolanaRpcGetAccountInfoSource(raw_url, transport=httpx.MockTransport(handler))
    db, paper, scanner = _build_scanner(config, provider, source)
    with caplog.at_level(logging.DEBUG):
        outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.held == 1
    stored_row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored_text = str(stored_row["payload_json"])
    stored = TokenSnapshot.model_validate(json.loads(stored_text))
    assert stored.raw["authority_evidence"]["status"] == "RPC_ERROR"
    assert stored.raw["authority_evidence"]["verified"] is False
    assert stored.raw["authority_evidence"]["endpoint"] == SAFE_RPC_ENDPOINT_LABEL
    for secret in (subdomain_secret, path_secret, userinfo_secret, query_secret):
        assert secret not in stored_text
        assert secret not in caplog.text
        assert secret not in stored.raw["authority_evidence"]["error"]
    assert raw_url not in stored_text
    assert raw_url not in caplog.text
    assert paper.get_open_position() is None


def test_injected_fetch_endpoint_and_error_are_sanitized_to_fixed_label(config):
    host_secret = "INJECTEDHOSTSECRET7788"
    path_secret = "INJECTEDPATHSECRET7789"
    ui_secret = "INJECTEDUISECRET7790"
    query_secret = "INJECTEDQUERYSECRET7791"
    raw_url = (
        f"https://user:{ui_secret}@{host_secret}.rpc.example.invalid"
        f"/v1/{path_secret}?token={query_secret}"
    )
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )

    class _RawEndpointSource:
        name = "mint_authority_rpc_getAccountInfo"
        synthetic = False

        async def get_account_info(self, mint_address, now):
            return MintAccountFetch(
                mint_address=mint_address,
                source=self.name,
                endpoint=raw_url,
                observed_at=now,
                error=f"RPC error at {raw_url}",
            )

    db, paper, scanner = _build_scanner(config, provider, _RawEndpointSource())
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.held == 1
    stored_row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored_text = str(stored_row["payload_json"])
    stored = TokenSnapshot.model_validate(json.loads(stored_text))
    evidence = stored.raw["authority_evidence"]
    assert evidence["status"] == "RPC_ERROR"
    assert evidence["endpoint"] == SAFE_RPC_ENDPOINT_LABEL
    for secret in (host_secret, path_secret, ui_secret, query_secret):
        assert secret not in stored_text
        assert secret not in evidence["error"]
    assert raw_url not in stored_text
    assert paper.get_open_position() is None


@pytest.mark.parametrize(
    ("raw_url", "secrets"),
    [
        (
            "https://user:INVALIDUISECRET@bad..host/v1/INVALIDPATHSECRET?token=INVALIDQUERYSECRET",
            ("INVALIDUISECRET", "INVALIDPATHSECRET", "INVALIDQUERYSECRET"),
        ),
        (
            "https://INVALIDQUERYHOST.invalid/v1/INVALIDPATHSECRET?token=INVALIDQUERYSECRET",
            ("INVALIDQUERYHOST", "INVALIDPATHSECRET", "INVALIDQUERYSECRET"),
        ),
        (
            "https://INVALIDFRAGMENTHOST.invalid/v1/INVALIDPATHSECRET#INVALIDFRAGMENTSECRET",
            ("INVALIDFRAGMENTHOST", "INVALIDPATHSECRET", "INVALIDFRAGMENTSECRET"),
        ),
        (
            "https://INVALIDBADPORTHOST.invalid:not-a-port/v1/INVALIDPATHSECRET",
            ("INVALIDBADPORTHOST", "INVALIDPATHSECRET"),
        ),
        (
            "http://INVALIDSCHEMEHOST.invalid/v1/INVALIDPATHSECRET",
            ("INVALIDSCHEMEHOST", "INVALIDPATHSECRET"),
        ),
        (
            "https://INVALIDDOTDOTHOST.invalid/v1/../INVALIDPATHSECRET",
            ("INVALIDDOTDOTHOST", "INVALIDPATHSECRET"),
        ),
    ],
)
def test_invalid_rpc_urls_never_echo_secrets_in_exceptions(raw_url, secrets):
    with pytest.raises(ValidationError) as exc_info:
        MintAuthorityRpcConfig(enabled=True, url=raw_url)
    config_text = str(exc_info.value)
    assert raw_url not in config_text
    for secret in secrets:
        assert secret not in config_text

    with pytest.raises(ValueError) as source_exc:
        SolanaRpcGetAccountInfoSource(raw_url)
    source_text = str(source_exc.value)
    assert raw_url not in source_text
    for secret in secrets:
        assert secret not in source_text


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


def _build_scanner(config, provider, source, *, enable_rpc: bool = True):
    if (
        enable_rpc
        and source is not None
        and not (config.mint_authority_rpc.enabled and config.mint_authority_rpc.url)
    ):
        config.mint_authority_rpc = MintAuthorityRpcConfig(
            enabled=True, url="https://rpc.example.invalid"
        )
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


def test_authority_persistence_failure_does_not_feed_risk_decision(config, monkeypatch):
    from contextlib import contextmanager
    import sqlite3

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
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))

    assert "AUTHORITY_EVIDENCE_PERSIST_FAILED" in outcome.errors
    assert assessed and "mint_authority" not in assessed[0].fields
    assert "freeze_authority" not in assessed[0].fields
    row = db.fetchone("SELECT payload_json FROM snapshots ORDER BY id DESC LIMIT 1")
    stored = TokenSnapshot.model_validate(json.loads(row["payload_json"]))
    assert "authority_evidence" not in stored.raw
    assert "mint_authority" not in stored.fields
    assert outcome.held == 1
    assert paper.get_open_position() is None
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert paper.reconcile()["ok"] is True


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
    data = token2022_mint_account_bytes(
        mint_authority=None,
        freeze_authority=None,
        extensions=((12, b"\x42" * 32),),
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
    assert stored.raw["authority_evidence"]["extension_type_ids"] == [12]
    assert stored.raw["authority_evidence"]["extension_types"] == ["PermanentDelegate"]
    assert "TOKEN_2022_UNREVIEWED_TLV_EXTENSION" in stored.fields["mint_authority"].note
    assessment = db.fetchone("SELECT label, reasons_json FROM assessments")
    reasons = json.loads(assessment["reasons_json"])
    assert assessment["label"] == "HOLD_INSUFFICIENT_DATA"
    assert "MINT_AUTHORITY_UNVERIFIED" in reasons
    assert paper.get_open_position() is None


def test_token2022_metadata_extensions_verify_base_authorities_only(config):
    snapshot = _good_without_authorities()
    provider = _FixtureRefreshProvider(
        [ProviderBatch(snapshots=[snapshot], errors=[], source="fixture", synthetic=True, requests_used=1)],
        [],
    )
    data = token2022_mint_account_bytes(
        mint_authority=None,
        freeze_authority=None,
        extensions=((18, b"P" * 64), (19, b"metadata fixture; not decoded")),
    )
    source = _FakeMintSource(
        lambda address, now: {
            "owner_program": TOKEN_2022_PROGRAM_ID,
            "data": data,
            "slot": 19,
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
    assert stored.fields["freeze_authority"].verified is True
    evidence = stored.raw["authority_evidence"]
    assert evidence["status"] == "VERIFIED_MINT_FREEZE_WITH_METADATA_EXTENSIONS"
    assert evidence["has_unreviewed_extensions"] is False
    assert evidence["extension_type_ids"] == [18, 19]
    assert evidence["extension_types"] == ["MetadataPointer", "TokenMetadata"]
    assert evidence["authority_verification_scope"] == "MINT_FREEZE_ONLY"
    assert evidence["metadata_extension_authorities_assessed"] is False
    assert "METADATA_POINTER_AND_UPDATE_AUTHORITIES_NOT_ASSESSED" in stored.fields[
        "mint_authority"
    ].note
    decision = db.fetchone("SELECT label, reasons_json FROM assessments ORDER BY id DESC LIMIT 1")
    assert decision["label"] == "PAPER_BUY_CANDIDATE"
    assert "AUTHORITIES_REVOKED" in json.loads(decision["reasons_json"])
    assert paper.get_open_position() is not None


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
    assert [address for address, _ in source.calls] == [hold.token_address]
    old_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, good.pair_address),
    )
    assert old_row is not None
    old_stored = TokenSnapshot.model_validate(json.loads(old_row["payload_json"]))
    assert "mint_authority" not in old_stored.fields
    assert "authority_evidence" not in old_stored.raw

    second_time = FIXED_NOW + timedelta(seconds=200)
    second = asyncio.run(scanner.run_scan(now=second_time))
    assert second.coverage["refreshed_pool_ids"] == [good.pair_key]
    assert [address for address, _ in source.calls] == [hold.token_address, good.token_address]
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
    assert [address for address, _ in source.calls] == [hold.token_address]
    old_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (first.scan_id, good.pair_address),
    )
    old_stored = TokenSnapshot.model_validate(json.loads(old_row["payload_json"]))
    assert "mint_authority" not in old_stored.fields
    assert "authority_evidence" not in old_stored.raw

    second_time = FIXED_NOW + timedelta(seconds=30)
    second = asyncio.run(scanner.run_scan(now=second_time))
    assert good.pair_key in second.coverage["evaluated_pool_ids"]
    assert "PENDING_REFRESH_FAILURES" in second.coverage["partial_reasons"]
    new_row = db.fetchone(
        "SELECT * FROM snapshots WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good.pair_address),
    )
    new_stored = TokenSnapshot.model_validate(json.loads(new_row["payload_json"]))
    assert "mint_authority" not in new_stored.fields
    assert "freeze_authority" not in new_stored.fields
    assert new_stored.raw["authority_evidence"]["status"] == "RPC_ERROR"
    assert new_stored.raw["authority_evidence"]["error"] == "RPC_HTTP_429"
    assert new_stored.raw["authority_evidence"]["endpoint"] == SAFE_RPC_ENDPOINT_LABEL
    assessment = db.fetchone(
        "SELECT label, reasons_json, missing_critical_json FROM assessments WHERE scan_id = ? AND pair_address = ?",
        (second.scan_id, good.pair_address),
    )
    assert assessment["label"] == "HOLD_INSUFFICIENT_DATA"
    reasons = json.loads(assessment["reasons_json"])
    assert "PENDING_REFRESH_FAILED" in reasons
    assert "MINT_AUTHORITY_MISSING" in reasons
    assert "mint_authority" in json.loads(assessment["missing_critical_json"])
    assert paper.get_open_position() is None


def _normal_cap_pools():
    from tests.test_geckoterminal import make_pool, new_pools_payload

    tags = "ABCDEFGHJKLMNPQRSTUV"
    pools = [
        make_pool(f"CapPool{tags[index]}", liquidity=1000.0 + index)
        for index in range(20)
    ]
    return pools, new_pools_payload(*pools)


def _pool_token_map(pools):
    return {
        f"solana:{pool['data']['attributes']['address']}": pool["data"]["relationships"][
            "base_token"
        ]["data"]["id"].split("_", 1)[1]
        for pool in pools
    }


def _gecko_provider_for_cap_test(pools, payload, calls):
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
    from tests.test_geckoterminal import gecko_config

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=payload)

    return GeckoTerminalReadOnlyProvider(
        gecko_config(ohlcv_pools_per_scan=0, max_retries=0, max_requests_per_minute=5),
        transport=httpx.MockTransport(handler),
    )


def _mock_rpc_source(rpc_calls, *, account_data):
    def rpc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        rpc_calls.append(body["params"][0])
        return httpx.Response(200, json=rpc_account_response(account_data, slot=11))

    return SolanaRpcGetAccountInfoSource(
        "https://rpc.example.invalid", transport=httpx.MockTransport(rpc_handler)
    )


def test_normal_scanner_caps_authority_lookups_to_selected_pools(config):
    pools, payload = _normal_cap_pools()
    pool_tokens = _pool_token_map(pools)
    provider_calls: list[str] = []
    provider = _gecko_provider_for_cap_test(pools, payload, provider_calls)
    rpc_calls: list[str] = []
    source = _mock_rpc_source(
        rpc_calls,
        account_data=mint_account_bytes(mint_authority=None, freeze_authority=None),
    )
    config.mint_authority_rpc = MintAuthorityRpcConfig(
        enabled=True, url="https://rpc.example.invalid"
    )
    db, paper, scanner = _build_scanner(config, provider, source)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    coverage = outcome.coverage
    assert coverage["returned"] == 20
    assert coverage["evaluated"] == 12
    assert coverage["deferred"] == 8
    assert coverage["excluded"] == 0
    assert coverage["authority_lookup_requests"] == 12
    assert len(rpc_calls) == 12
    assert len(set(rpc_calls)) == 12
    evaluated_ids = set(coverage["evaluated_pool_ids"])
    deferred_ids = set(coverage["deferred_pool_ids"])
    assert len(evaluated_ids) == 12
    assert len(deferred_ids) == 8
    evaluated_tokens = {pool_tokens[pool_id] for pool_id in evaluated_ids}
    deferred_tokens = {pool_tokens[pool_id] for pool_id in deferred_ids}
    assert set(rpc_calls) == evaluated_tokens
    assert set(rpc_calls).isdisjoint(deferred_tokens)
    for pool in pools:
        pair_address = pool["data"]["attributes"]["address"]
        pool_id = f"solana:{pair_address}"
        row = db.fetchone(
            "SELECT payload_json FROM snapshots WHERE pair_address = ? ORDER BY id DESC LIMIT 1",
            (pair_address,),
        )
        stored = TokenSnapshot.model_validate(json.loads(row["payload_json"]))
        if pool_id in evaluated_ids:
            assert stored.raw["authority_evidence"]["status"] == "VERIFIED"
            assert stored.raw["authority_evidence"]["endpoint"] == SAFE_RPC_ENDPOINT_LABEL
            assert stored.fields["mint_authority"].verified is True
            assert stored.fields["mint_authority"].endpoint == SAFE_RPC_ENDPOINT_LABEL
        else:
            assert "authority_evidence" not in stored.raw
            assert "mint_authority" not in stored.fields
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 12
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue WHERE status = 'PENDING'")["c"] == 8
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 20
    assert db.fetchone("SELECT COUNT(DISTINCT first_seen_at) AS c FROM pool_discovery")["c"] == 1
    assert db.fetchone("SELECT first_seen_at FROM pool_discovery LIMIT 1")["first_seen_at"] == to_iso(FIXED_NOW)
    assert paper.reconcile()["ok"] is True


def test_normal_scanner_rotates_queue_without_extra_authority_lookups(config):
    pools, payload = _normal_cap_pools()
    pool_tokens = _pool_token_map(pools)
    provider_calls: list[str] = []
    provider = _gecko_provider_for_cap_test(pools, payload, provider_calls)
    rpc_calls: list[str] = []
    source = _mock_rpc_source(
        rpc_calls,
        account_data=mint_account_bytes(mint_authority=None, freeze_authority=None),
    )
    config.mint_authority_rpc = MintAuthorityRpcConfig(
        enabled=True, url="https://rpc.example.invalid"
    )
    db, paper, scanner = _build_scanner(config, provider, source)
    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    first_calls = list(rpc_calls)
    assert len(first_calls) == 12
    assert set(first_calls) == {
        pool_tokens[pool_id] for pool_id in first.coverage["evaluated_pool_ids"]
    }
    first_deferred_ids = set(first.coverage["deferred_pool_ids"])
    assert len(first_deferred_ids) == 8

    second_time = FIXED_NOW + timedelta(seconds=61)
    second = asyncio.run(scanner.run_scan(now=second_time))
    second_calls = rpc_calls[12:]
    assert len(second_calls) == 12
    second_evaluated_ids = set(second.coverage["evaluated_pool_ids"])
    second_deferred_ids = set(second.coverage["deferred_pool_ids"])
    assert len(second_evaluated_ids) == 12
    assert len(second_deferred_ids) == 8
    assert first_deferred_ids <= second_evaluated_ids
    second_evaluated_tokens = {pool_tokens[pool_id] for pool_id in second_evaluated_ids}
    second_deferred_tokens = {pool_tokens[pool_id] for pool_id in second_deferred_ids}
    assert set(second_calls) == second_evaluated_tokens
    assert set(second_calls).isdisjoint(second_deferred_tokens)
    assert all(len(path) > 0 for path in provider_calls)
    assert sum(path.endswith("/new_pools") for path in provider_calls) == 2
    assert db.fetchone("SELECT COUNT(*) AS c FROM snapshots")["c"] == 40
    assert db.fetchone("SELECT COUNT(*) AS c FROM assessments")["c"] == 24
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 20
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue WHERE status = 'PENDING'")["c"] == 8
    assert db.fetchone("SELECT COUNT(DISTINCT first_seen_at) AS c FROM pool_discovery")["c"] == 1
    assert db.fetchone("SELECT first_seen_at FROM pool_discovery LIMIT 1")["first_seen_at"] == to_iso(FIXED_NOW)
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_requests")["c"] <= provider.max_requests_per_minute <= 5
    assert paper.reconcile()["ok"] is True


@pytest.mark.parametrize(
    ("enabled", "url"),
    [
        (False, "https://rpc.example.invalid"),
        (False, ""),
        (True, ""),
    ],
)
def test_normal_scanner_disabled_rpc_makes_zero_authority_lookups(config, enabled, url):
    pools, payload = _normal_cap_pools()
    provider_calls: list[str] = []
    provider = _gecko_provider_for_cap_test(pools, payload, provider_calls)
    rpc_calls: list[str] = []
    source = _mock_rpc_source(
        rpc_calls,
        account_data=mint_account_bytes(mint_authority=None, freeze_authority=None),
    )
    config.mint_authority_rpc = MintAuthorityRpcConfig()
    config.mint_authority_rpc.enabled = enabled
    config.mint_authority_rpc.url = url
    db, paper, scanner = _build_scanner(config, provider, source, enable_rpc=False)
    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert rpc_calls == []
    assert outcome.coverage["evaluated"] == 12
    assert outcome.coverage["deferred"] == 8
    assert outcome.coverage["authority_lookup_requests"] == 0
    for row in db.fetchall("SELECT payload_json FROM snapshots"):
        assert "authority_evidence" not in row["payload_json"]
        assert "mint_authority" not in row["payload_json"]
    assert paper.reconcile()["ok"] is True
