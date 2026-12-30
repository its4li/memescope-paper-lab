from __future__ import annotations

import base64
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from memescope.config import _validate_https_base_url
from memescope.models import FieldValue, TokenSnapshot, ensure_utc, to_iso, utcnow
from memescope.solana_mint import (
    DEFAULT_RPC_SOURCE_NAME,
    SAFE_RPC_ENDPOINT_LABEL,
    SPL_TOKEN_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    _post_without_httpx_url_logging,
    base58_encode,
    redact_url_secrets,
)

WRAPPED_SOL_NATIVE_MINT = "So11111111111111111111111111111111111111112"
MAX_U64 = (1 << 64) - 1
MAX_HOLDER_ACCOUNTS = 50_000
RPC_REQUEST_ID = 73
BASE_TOKEN_ACCOUNT_SIZE = 165
TOKEN_2022_ACCOUNT_TYPE_OFFSET = 165
TOKEN_2022_ACCOUNT_TLV_OFFSET = 166
TOKEN_2022_ACCOUNT_TYPE = 2
TOKEN_2022_HOLDER_SAFE_MINT_EXTENSIONS = frozenset({18, 19})  # MetadataPointer, TokenMetadata
TOKEN_2022_HOLDER_SAFE_ACCOUNT_EXTENSIONS = frozenset({7})  # ImmutableOwner, zero-byte value
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX = {char: index for index, char in enumerate(_BASE58_ALPHABET)}
_HTTPX_LOGGER = logging.getLogger("httpx")


class HolderReconciliationError(ValueError):
    """Raised when RPC data cannot support a complete, same-slot holder snapshot."""


@dataclass(frozen=True)
class ParsedTokenAccount:
    address: str
    owner_authority: str
    raw_amount: int
    frozen: bool
    extension_type_ids: tuple[int, ...]
    account_data_sha256: str


@dataclass(frozen=True)
class HolderConcentrationFetch:
    mint_address: str
    source: str
    endpoint: str
    observed_at: datetime
    owner_program: str | None = None
    slot: int | None = None
    supply_raw: int | None = None
    decimals: int | None = None
    value_pct: float | None = None
    account_count: int = 0
    unique_account_count: int = 0
    positive_account_count: int = 0
    positive_owner_count: int = 0
    zero_balance_count: int = 0
    frozen_account_count: int = 0
    duplicate_pubkeys_deduplicated: int = 0
    raw_hash: str | None = None
    error: str | None = None
    requests_used: int = 0

    @property
    def ok(self) -> bool:
        return self.error is None and self.value_pct is not None and self.slot is not None

    @property
    def reason(self) -> str | None:
        return self.error


@dataclass(frozen=True)
class _RpcResult:
    slot: int | None
    value: Any
    error: str | None
    raw_hash: str | None


def base58_decode_pubkey(value: Any, *, label: str = "PUBKEY") -> bytes:
    if not isinstance(value, str) or not value or len(value) > 44:
        raise HolderReconciliationError(f"INVALID_{label}")
    number = 0
    for char in value:
        digit = _BASE58_INDEX.get(char)
        if digit is None:
            raise HolderReconciliationError(f"INVALID_{label}")
        number = number * 58 + digit
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading_zeroes = len(value) - len(value.lstrip("1"))
    decoded = b"\x00" * leading_zeroes + body
    if len(decoded) != 32 or base58_encode(decoded) != value:
        raise HolderReconciliationError(f"INVALID_{label}")
    return decoded


def _parse_token_2022_account_extensions(data: bytes) -> tuple[int, ...]:
    if len(data) == BASE_TOKEN_ACCOUNT_SIZE:
        return ()
    if len(data) < TOKEN_2022_ACCOUNT_TLV_OFFSET:
        raise HolderReconciliationError("TOKEN_2022_ACCOUNT_EXTENSION_HEADER_MISSING")
    account_type = data[TOKEN_2022_ACCOUNT_TYPE_OFFSET]
    if account_type != TOKEN_2022_ACCOUNT_TYPE:
        raise HolderReconciliationError("TOKEN_2022_INVALID_ACCOUNT_TYPE")
    tlv = data[TOKEN_2022_ACCOUNT_TLV_OFFSET:]
    extension_ids: list[int] = []
    seen: set[int] = set()
    offset = 0
    while offset < len(tlv):
        remaining = len(tlv) - offset
        if remaining < 4:
            if all(byte == 0 for byte in tlv[offset:]):
                break
            raise HolderReconciliationError("TOKEN_2022_TRUNCATED_ACCOUNT_TLV")
        extension_id = int.from_bytes(tlv[offset:offset + 2], "little")
        length = int.from_bytes(tlv[offset + 2:offset + 4], "little")
        if extension_id == 0:
            if any(tlv[offset:]):
                raise HolderReconciliationError("TOKEN_2022_INVALID_ACCOUNT_PADDING")
            break
        end = offset + 4 + length
        if end > len(tlv):
            raise HolderReconciliationError("TOKEN_2022_TRUNCATED_ACCOUNT_TLV_VALUE")
        if extension_id in seen:
            raise HolderReconciliationError("TOKEN_2022_DUPLICATE_ACCOUNT_EXTENSION")
        if extension_id not in TOKEN_2022_HOLDER_SAFE_ACCOUNT_EXTENSIONS or length != 0:
            raise HolderReconciliationError("TOKEN_2022_UNSUPPORTED_ACCOUNT_EXTENSION")
        seen.add(extension_id)
        extension_ids.append(extension_id)
        offset = end
    return tuple(extension_ids)


def parse_token_account(
    address: str,
    account_owner_program: str,
    data: bytes,
    *,
    mint_address: str,
    expected_program: str,
) -> ParsedTokenAccount:
    if expected_program not in {SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID}:
        raise HolderReconciliationError("UNSUPPORTED_TOKEN_PROGRAM")
    if account_owner_program != expected_program:
        raise HolderReconciliationError("TOKEN_ACCOUNT_PROGRAM_MISMATCH")
    account_key = base58_decode_pubkey(address, label="TOKEN_ACCOUNT_PUBKEY")
    del account_key  # validation only; the address string is retained for de-duplication
    mint_key = base58_decode_pubkey(mint_address, label="MINT_PUBKEY")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise HolderReconciliationError("TOKEN_ACCOUNT_DATA_NOT_BYTES")
    raw = bytes(data)
    if expected_program == SPL_TOKEN_PROGRAM_ID and len(raw) != BASE_TOKEN_ACCOUNT_SIZE:
        raise HolderReconciliationError("INVALID_SPL_TOKEN_ACCOUNT_LENGTH")
    if expected_program == TOKEN_2022_PROGRAM_ID and len(raw) < BASE_TOKEN_ACCOUNT_SIZE:
        raise HolderReconciliationError("TOKEN_2022_TOKEN_ACCOUNT_TOO_SHORT")
    if raw[0:32] != mint_key:
        raise HolderReconciliationError("TOKEN_ACCOUNT_MINT_MISMATCH")
    owner_bytes = raw[32:64]
    if len(owner_bytes) != 32:
        raise HolderReconciliationError("TOKEN_ACCOUNT_OWNER_MISSING")
    owner_authority = base58_encode(owner_bytes)
    state = raw[108]
    if state not in (1, 2):
        raise HolderReconciliationError("TOKEN_ACCOUNT_NOT_INITIALIZED")
    extension_ids: tuple[int, ...] = ()
    if expected_program == TOKEN_2022_PROGRAM_ID:
        extension_ids = _parse_token_2022_account_extensions(raw)
    raw_amount = int.from_bytes(raw[64:72], "little")
    return ParsedTokenAccount(
        address=address,
        owner_authority=owner_authority,
        raw_amount=raw_amount,
        frozen=(state == 2),
        extension_type_ids=extension_ids,
        account_data_sha256=hashlib.sha256(raw).hexdigest(),
    )


class SolanaRpcHolderConcentrationSource:
    """Read-only, explicit-endpoint adapter requiring exact finalized-slot equality."""

    name = DEFAULT_RPC_SOURCE_NAME
    synthetic = False

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        max_accounts: int = MAX_HOLDER_ACCOUNTS,
    ):
        if not isinstance(url, str) or not url.strip():
            raise ValueError("holder RPC URL must be explicitly configured")
        if isinstance(max_accounts, bool) or not isinstance(max_accounts, int) or not 1 <= max_accounts <= MAX_HOLDER_ACCOUNTS:
            raise ValueError("holder RPC max_accounts is out of range")
        self.url = _validate_https_base_url(url)
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport
        self.max_accounts = max_accounts
        self.endpoint = SAFE_RPC_ENDPOINT_LABEL

    def __repr__(self) -> str:
        return f"SolanaRpcHolderConcentrationSource(endpoint={SAFE_RPC_ENDPOINT_LABEL!r})"

    def _safe_error(self, value: Any) -> str:
        text = redact_url_secrets(value, raw_url=self.url)
        return " ".join(text.split())[:160]

    async def _rpc_call(
        self,
        method: str,
        params: list[Any],
        *,
        observed_at: datetime,
    ) -> _RpcResult:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "MemeScopePaperLab/0.2 (read-only; Solana holder evidence)",
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_seconds),
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        body = {"jsonrpc": "2.0", "id": RPC_REQUEST_ID, "method": method, "params": params}
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await _post_without_httpx_url_logging(client, self.url, json_body=body)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            return _RpcResult(None, None, f"RPC_NETWORK_ERROR:{type(exc).__name__}", None)
        except Exception as exc:
            return _RpcResult(None, None, f"RPC_CLIENT_ERROR:{type(exc).__name__}", None)
        if response.status_code != 200:
            return _RpcResult(None, None, f"RPC_HTTP_{response.status_code}", None)
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return _RpcResult(None, None, "RPC_MALFORMED_JSON", None)
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return _RpcResult(None, None, "RPC_INVALID_ENVELOPE", None)
        response_id = payload.get("id")
        if type(response_id) is not int or response_id != RPC_REQUEST_ID:
            return _RpcResult(None, None, "RPC_ID_MISMATCH", None)
        rpc_error = payload.get("error")
        if rpc_error is not None:
            code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
            message = rpc_error.get("message", "RPC_ERROR") if isinstance(rpc_error, dict) else "RPC_ERROR"
            safe_message = self._safe_error(message)
            reason = f"RPC_ERROR:{code}:{safe_message}" if code is not None else f"RPC_ERROR:{safe_message}"
            return _RpcResult(None, None, reason, None)
        result = payload.get("result")
        if not isinstance(result, dict):
            return _RpcResult(None, None, "RPC_INVALID_RESULT", None)
        context = result.get("context")
        if not isinstance(context, dict):
            return _RpcResult(None, None, "RPC_MISSING_CONTEXT", None)
        slot = context.get("slot")
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            return _RpcResult(None, None, "RPC_INVALID_SLOT", None)
        if "value" not in result:
            return _RpcResult(slot, None, "RPC_MISSING_VALUE", None)
        body_hash = hashlib.sha256(response.content).hexdigest()
        return _RpcResult(slot, result["value"], None, body_hash)

    async def get_top10_concentration(
        self,
        mint_address: str,
        owner_program: str,
        expected_decimals: int,
        now: datetime | None = None,
    ) -> HolderConcentrationFetch:
        observed_at = ensure_utc(now or utcnow())
        base = {
            "mint_address": str(mint_address or ""),
            "source": self.name,
            "endpoint": self.endpoint,
            "observed_at": observed_at,
            "owner_program": owner_program,
        }
        requests_used = 0
        if mint_address == WRAPPED_SOL_NATIVE_MINT:
            return HolderConcentrationFetch(**base, error="WRAPPED_SOL_NATIVE_MINT_UNSUPPORTED")
        if owner_program not in {SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID}:
            return HolderConcentrationFetch(**base, error="UNSUPPORTED_TOKEN_PROGRAM")
        if isinstance(expected_decimals, bool) or not isinstance(expected_decimals, int) or not 0 <= expected_decimals <= 255:
            return HolderConcentrationFetch(**base, error="INVALID_MINT_DECIMALS")
        try:
            base58_decode_pubkey(mint_address, label="MINT_PUBKEY")
        except HolderReconciliationError as exc:
            return HolderConcentrationFetch(**base, error=str(exc))

        supply_result = await self._rpc_call(
            "getTokenSupply",
            [mint_address, {"commitment": "finalized"}],
            observed_at=observed_at,
        )
        requests_used += 1
        if supply_result.error:
            return HolderConcentrationFetch(**base, requests_used=requests_used, error=supply_result.error)
        supply_value = supply_result.value
        if not isinstance(supply_value, dict):
            return HolderConcentrationFetch(**base, slot=supply_result.slot, requests_used=requests_used, error="RPC_INVALID_SUPPLY_VALUE")
        supply_text = supply_value.get("amount")
        if not isinstance(supply_text, str) or re.fullmatch(r"(?:0|[1-9][0-9]*)", supply_text) is None:
            return HolderConcentrationFetch(**base, slot=supply_result.slot, requests_used=requests_used, error="RPC_INVALID_RAW_SUPPLY")
        supply_raw = int(supply_text)
        decimals = supply_value.get("decimals")
        if isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 255:
            return HolderConcentrationFetch(**base, slot=supply_result.slot, supply_raw=supply_raw, requests_used=requests_used, error="RPC_INVALID_SUPPLY_DECIMALS")
        if decimals != expected_decimals:
            return HolderConcentrationFetch(**base, slot=supply_result.slot, supply_raw=supply_raw, decimals=decimals, requests_used=requests_used, error="MINT_SUPPLY_DECIMALS_MISMATCH")
        if supply_raw <= 0 or supply_raw > MAX_U64:
            return HolderConcentrationFetch(**base, slot=supply_result.slot, supply_raw=supply_raw, decimals=decimals, requests_used=requests_used, error="INVALID_RAW_SUPPLY_RANGE")

        accounts_result = await self._rpc_call(
            "getProgramAccounts",
            [
                owner_program,
                {
                    "encoding": "base64",
                    "commitment": "finalized",
                    "withContext": True,
                    "minContextSlot": supply_result.slot,
                    "filters": [{"memcmp": {"offset": 0, "bytes": mint_address}}],
                },
            ],
            observed_at=observed_at,
        )
        requests_used += 1
        if accounts_result.error:
            return HolderConcentrationFetch(
                **base, slot=accounts_result.slot, supply_raw=supply_raw, decimals=decimals,
                requests_used=requests_used, error=accounts_result.error,
            )
        if accounts_result.slot != supply_result.slot:
            return HolderConcentrationFetch(
                **base, slot=accounts_result.slot, supply_raw=supply_raw, decimals=decimals,
                requests_used=requests_used, error="FINALIZED_CONTEXT_SLOT_MISMATCH",
            )
        if not isinstance(accounts_result.value, list):
            return HolderConcentrationFetch(
                **base, slot=accounts_result.slot, supply_raw=supply_raw, decimals=decimals,
                requests_used=requests_used, error="RPC_INVALID_ACCOUNT_LIST",
            )
        if len(accounts_result.value) > self.max_accounts:
            return HolderConcentrationFetch(
                **base, slot=accounts_result.slot, supply_raw=supply_raw, decimals=decimals,
                account_count=len(accounts_result.value), requests_used=requests_used,
                error="RPC_ACCOUNT_LIST_EXCEEDS_SAFE_CAP",
            )

        parsed_by_pubkey: dict[str, ParsedTokenAccount] = {}
        duplicate_count = 0
        try:
            for item in accounts_result.value:
                if not isinstance(item, dict):
                    raise HolderReconciliationError("RPC_MALFORMED_ACCOUNT_ENTRY")
                address = item.get("pubkey")
                account = item.get("account")
                if not isinstance(account, dict):
                    raise HolderReconciliationError("RPC_MALFORMED_ACCOUNT")
                if account.get("owner") != owner_program:
                    raise HolderReconciliationError("TOKEN_ACCOUNT_PROGRAM_MISMATCH")
                if account.get("executable") is not False:
                    raise HolderReconciliationError("TOKEN_ACCOUNT_EXECUTABLE_OR_MALFORMED")
                lamports = account.get("lamports")
                if isinstance(lamports, bool) or not isinstance(lamports, int) or not 0 <= lamports <= MAX_U64:
                    raise HolderReconciliationError("TOKEN_ACCOUNT_INVALID_LAMPORTS")
                data_field = account.get("data")
                if not (
                    isinstance(data_field, list) and len(data_field) == 2
                    and isinstance(data_field[0], str) and data_field[1] == "base64"
                ):
                    raise HolderReconciliationError("TOKEN_ACCOUNT_INVALID_DATA_ENCODING")
                try:
                    account_bytes = base64.b64decode(data_field[0], validate=True)
                except Exception:
                    raise HolderReconciliationError("TOKEN_ACCOUNT_INVALID_BASE64") from None
                parsed = parse_token_account(
                    address, owner_program, account_bytes,
                    mint_address=mint_address, expected_program=owner_program,
                )
                previous = parsed_by_pubkey.get(parsed.address)
                if previous is not None:
                    if previous.account_data_sha256 != parsed.account_data_sha256:
                        raise HolderReconciliationError("DUPLICATE_ACCOUNT_CONFLICT")
                    duplicate_count += 1
                    continue
                parsed_by_pubkey[parsed.address] = parsed
        except HolderReconciliationError as exc:
            return HolderConcentrationFetch(
                **base, slot=accounts_result.slot, supply_raw=supply_raw, decimals=decimals,
                account_count=len(accounts_result.value), unique_account_count=len(parsed_by_pubkey),
                duplicate_pubkeys_deduplicated=duplicate_count, requests_used=requests_used,
                error=str(exc),
            )

        total = sum(account.raw_amount for account in parsed_by_pubkey.values())
        if total > MAX_U64:
            return HolderConcentrationFetch(
                **base, slot=accounts_result.slot, supply_raw=supply_raw, decimals=decimals,
                account_count=len(accounts_result.value), unique_account_count=len(parsed_by_pubkey),
                duplicate_pubkeys_deduplicated=duplicate_count, requests_used=requests_used,
                error="RAW_BALANCE_SUM_OVERFLOW",
            )
        if total != supply_raw:
            return HolderConcentrationFetch(
                **base, slot=accounts_result.slot, supply_raw=supply_raw, decimals=decimals,
                account_count=len(accounts_result.value), unique_account_count=len(parsed_by_pubkey),
                duplicate_pubkeys_deduplicated=duplicate_count, requests_used=requests_used,
                error="RAW_BALANCE_SUPPLY_MISMATCH",
            )

        owner_balances: dict[str, int] = {}
        zero_count = 0
        frozen_count = 0
        positive_accounts = 0
        digest = hashlib.sha256()
        for account in sorted(parsed_by_pubkey.values(), key=lambda item: item.address):
            digest.update(account.address.encode("ascii"))
            digest.update(b"\0")
            digest.update(account.account_data_sha256.encode("ascii"))
            digest.update(b"\n")
            if account.frozen:
                frozen_count += 1
            if account.raw_amount == 0:
                zero_count += 1
                continue
            positive_accounts += 1
            owner_balances[account.owner_authority] = (
                owner_balances.get(account.owner_authority, 0) + account.raw_amount
            )
        top10_raw = sum(sorted(owner_balances.values(), reverse=True)[:10])
        value_pct = (top10_raw / supply_raw) * 100.0
        return HolderConcentrationFetch(
            **base,
            slot=accounts_result.slot,
            supply_raw=supply_raw,
            decimals=decimals,
            value_pct=value_pct,
            account_count=len(accounts_result.value),
            unique_account_count=len(parsed_by_pubkey),
            positive_account_count=positive_accounts,
            positive_owner_count=len(owner_balances),
            zero_balance_count=zero_count,
            frozen_account_count=frozen_count,
            duplicate_pubkeys_deduplicated=duplicate_count,
            raw_hash=digest.hexdigest(),
            requests_used=requests_used,
        )


def apply_holder_concentration_evidence(
    snapshot: TokenSnapshot,
    fetch: HolderConcentrationFetch,
    now: datetime,
) -> TokenSnapshot:
    """Attach only an exact-slot, exact-supply verified owner concentration."""

    observed_now = ensure_utc(now)
    copied = snapshot.model_copy(deep=True)
    copied.fetched_at = max(ensure_utc(copied.fetched_at), observed_now)
    raw = dict(copied.raw) if isinstance(copied.raw, dict) else {}
    evidence: dict[str, Any] = {
        "status": "VERIFIED" if fetch.ok else "UNKNOWN_HOLD",
        "mint_address": copied.token_address,
        "source": DEFAULT_RPC_SOURCE_NAME,
        "endpoint": SAFE_RPC_ENDPOINT_LABEL,
        "methods": ["getTokenSupply", "getProgramAccounts"],
        "commitment": "finalized",
        "slot": fetch.slot,
        "owner_program": fetch.owner_program,
        "supply_raw": str(fetch.supply_raw) if fetch.supply_raw is not None else None,
        "decimals": fetch.decimals,
        "account_count": fetch.account_count,
        "unique_account_count": fetch.unique_account_count,
        "positive_account_count": fetch.positive_account_count,
        "positive_owner_count": fetch.positive_owner_count,
        "zero_balance_count": fetch.zero_balance_count,
        "frozen_account_count": fetch.frozen_account_count,
        "duplicate_pubkeys_deduplicated": fetch.duplicate_pubkeys_deduplicated,
        "raw_hash": fetch.raw_hash,
        "error": fetch.error,
        "observed_at": to_iso(observed_now),
        "owner_semantics": "token-account owner authority; includes pool/treasury/PDA authorities without exclusion",
        "verified": fetch.ok,
    }
    raw["holder_concentration_evidence"] = evidence
    copied.raw = raw
    if fetch.ok and fetch.value_pct is not None:
        copied.fields["top10_holder_pct"] = FieldValue(
            value=float(fetch.value_pct),
            observed_at=observed_now,
            source=DEFAULT_RPC_SOURCE_NAME,
            synthetic=False,
            verified=True,
            note=(
                f"Top-10 raw-balance concentration grouped by token-account owner authority; "
                f"all positive accounts reconcile to raw supply at finalized slot {fetch.slot}. "
                "Pool/treasury/PDA authorities are included and are not asserted to be unique humans."
            )[:500],
            chain=copied.chain,
            token_address=copied.token_address,
            pair_address=copied.pair_address,
            endpoint=SAFE_RPC_ENDPOINT_LABEL,
            query="getTokenSupply + getProgramAccounts; exact finalized context-slot equality; raw supply reconciliation",
            raw_hash=fetch.raw_hash,
        )
    return copied
