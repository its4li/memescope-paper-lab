from __future__ import annotations

import base64
import hashlib
import inspect
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import httpx

from memescope.config import _validate_https_base_url
from memescope.models import FieldValue, TokenSnapshot, ensure_utc, to_iso, utcnow

SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SUPPORTED_MINT_OWNERS = {SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID}
SPL_MINT_ACCOUNT_SIZE = 82
DEFAULT_RPC_SOURCE_NAME = "solana_rpc_getAccountInfo"
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_RPC_USER_AGENT = "MemeScopePaperLab/0.2 (read-only; Solana getAccountInfo)"


class MintAccountParseError(ValueError):
    """Raised when a mint account cannot be validated safely."""


def base58_encode(data: bytes) -> str:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("base58 input must be bytes")
    raw = bytes(data)
    number = int.from_bytes(raw, "big")
    encoded: list[str] = []
    while number > 0:
        number, remainder = divmod(number, 58)
        encoded.append(_BASE58_ALPHABET[remainder])
    leading_zeroes = len(raw) - len(raw.lstrip(b"\x00"))
    return "1" * leading_zeroes + "".join(reversed(encoded))


@dataclass(frozen=True)
class ParsedMintAccount:
    owner_program: str
    mint_authority: str | None
    freeze_authority: str | None
    is_initialized: bool
    has_unreviewed_extensions: bool
    extension_bytes: int
    supply: int
    decimals: int
    account_data_sha256: str

    @property
    def has_unreviewed_tlv_extension(self) -> bool:
        return self.has_unreviewed_extensions


def _parse_option_pubkey(raw: bytes, offset: int, label: str) -> str | None:
    tag = int.from_bytes(raw[offset : offset + 4], "little")
    key_bytes = raw[offset + 4 : offset + 36]
    if tag not in (0, 1):
        raise MintAccountParseError(f"INVALID_{label}_OPTION_TAG:{tag}")
    if tag == 0:
        if any(key_bytes):
            raise MintAccountParseError(f"INCONSISTENT_{label}_OPTION_PUBKEY")
        return None
    if not any(key_bytes):
        raise MintAccountParseError(f"ZERO_{label}_PUBKEY")
    return base58_encode(key_bytes)


def parse_spl_mint_account(data: bytes, owner_program: str) -> ParsedMintAccount:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise MintAccountParseError("MINT_DATA_NOT_BYTES")
    owner = str(owner_program or "").strip()
    if owner not in SUPPORTED_MINT_OWNERS:
        raise MintAccountParseError(f"UNSUPPORTED_OWNER_PROGRAM:{owner or 'MISSING'}")
    raw = bytes(data)
    if len(raw) < SPL_MINT_ACCOUNT_SIZE:
        raise MintAccountParseError("MINT_ACCOUNT_TOO_SHORT")
    if owner == SPL_TOKEN_PROGRAM_ID and len(raw) != SPL_MINT_ACCOUNT_SIZE:
        raise MintAccountParseError("INVALID_SPL_MINT_ACCOUNT_LENGTH")
    extension_bytes = max(0, len(raw) - SPL_MINT_ACCOUNT_SIZE) if owner == TOKEN_2022_PROGRAM_ID else 0
    has_unreviewed_extensions = extension_bytes > 0
    mint_authority = _parse_option_pubkey(raw, 0, "MINT_AUTHORITY")
    supply = int.from_bytes(raw[36:44], "little")
    decimals = raw[44]
    initialized_raw = raw[45]
    if initialized_raw not in (0, 1):
        raise MintAccountParseError(f"INVALID_INITIALIZED_FLAG:{initialized_raw}")
    freeze_authority = _parse_option_pubkey(raw, 46, "FREEZE_AUTHORITY")
    return ParsedMintAccount(
        owner_program=owner,
        mint_authority=mint_authority,
        freeze_authority=freeze_authority,
        is_initialized=bool(initialized_raw),
        has_unreviewed_extensions=has_unreviewed_extensions,
        extension_bytes=extension_bytes,
        supply=supply,
        decimals=decimals,
        account_data_sha256=hashlib.sha256(raw).hexdigest(),
    )


@dataclass(frozen=True)
class MintAccountFetch:
    mint_address: str
    source: str
    endpoint: str
    observed_at: datetime
    owner_program: str | None = None
    data: bytes | None = None
    slot: int | None = None
    error: str | None = None
    http_status: int | None = None
    synthetic: bool = False

    @property
    def owner(self) -> str | None:
        return self.owner_program


class GetAccountInfoSource(Protocol):
    async def get_account_info(self, mint_address: str, now: datetime) -> MintAccountFetch:
        ...


class SolanaRpcGetAccountInfoSource:
    """Single-attempt read-only JSON-RPC getAccountInfo client (no auth, no retries)."""

    name = DEFAULT_RPC_SOURCE_NAME
    synthetic = False

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not isinstance(url, str) or not url.strip():
            raise ValueError("Solana RPC URL must be explicitly configured")
        self.url = _validate_https_base_url(url)
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport

    async def get_account_info(self, mint_address: str, now: datetime | None = None) -> MintAccountFetch:
        observed_at = ensure_utc(now or utcnow())
        address = str(mint_address or "").strip()
        base = {
            "mint_address": address,
            "source": self.name,
            "endpoint": self.url,
            "observed_at": observed_at,
            "synthetic": bool(self.synthetic),
        }
        if not address:
            return MintAccountFetch(**base, error="INVALID_MINT_ADDRESS")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": _RPC_USER_AGENT,
        }
        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout_seconds),
            "headers": headers,
            "follow_redirects": False,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getAccountInfo",
            "params": [address, {"encoding": "base64"}],
        }
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await client.post(self.url, json=body)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            return MintAccountFetch(
                **base,
                error=f"RPC_NETWORK_ERROR:{type(exc).__name__}",
            )
        except Exception as exc:  # defensive: RPC errors stay fail-closed
            return MintAccountFetch(
                **base,
                error=f"RPC_CLIENT_ERROR:{type(exc).__name__}",
            )
        status = response.status_code
        if status != 200:
            return MintAccountFetch(**base, error=f"RPC_HTTP_{status}", http_status=status)
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return MintAccountFetch(**base, error="RPC_MALFORMED_JSON", http_status=status)
        if not isinstance(payload, dict):
            return MintAccountFetch(**base, error="RPC_MALFORMED_RESPONSE", http_status=status)
        rpc_error = payload.get("error")
        if rpc_error is not None:
            code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
            message = rpc_error.get("message") if isinstance(rpc_error, dict) else str(rpc_error)
            safe_message = " ".join(str(message or "").split())[:120]
            return MintAccountFetch(
                **base,
                error=f"RPC_ERROR:{code}:{safe_message}" if code is not None else f"RPC_ERROR:{safe_message}",
                http_status=status,
            )
        result = payload.get("result")
        if not isinstance(result, dict):
            return MintAccountFetch(**base, error="RPC_MISSING_RESULT", http_status=status)
        slot: int | None = None
        context = result.get("context")
        if isinstance(context, dict):
            raw_slot = context.get("slot")
            if isinstance(raw_slot, int) and not isinstance(raw_slot, bool) and raw_slot >= 0:
                slot = raw_slot
        value = result.get("value")
        if value is None:
            return MintAccountFetch(**base, error="ACCOUNT_NOT_FOUND", http_status=status, slot=slot)
        if not isinstance(value, dict):
            return MintAccountFetch(
                **base, error="RPC_INVALID_VALUE", http_status=status, slot=slot
            )
        owner = value.get("owner")
        if not isinstance(owner, str) or not owner.strip():
            return MintAccountFetch(
                **base, error="RPC_MISSING_OWNER", http_status=status, slot=slot
            )
        data_field = value.get("data")
        data_bytes: bytes | None = None
        if isinstance(data_field, list) and len(data_field) == 2 and data_field[1] == "base64":
            encoded = data_field[0]
            if not isinstance(encoded, str):
                return MintAccountFetch(
                    **base, error="RPC_INVALID_ACCOUNT_DATA", http_status=status, slot=slot
                )
            try:
                data_bytes = base64.b64decode(encoded, validate=True)
            except Exception:
                return MintAccountFetch(
                    **base, error="RPC_INVALID_BASE64", http_status=status, slot=slot
                )
        elif isinstance(data_field, str):
            try:
                data_bytes = base64.b64decode(data_field, validate=True)
            except Exception:
                return MintAccountFetch(
                    **base, error="RPC_INVALID_BASE64", http_status=status, slot=slot
                )
        else:
            return MintAccountFetch(
                **base, error="RPC_INVALID_ACCOUNT_DATA", http_status=status, slot=slot
            )
        return MintAccountFetch(
            **base,
            owner_program=owner.strip(),
            data=data_bytes,
            slot=slot,
            error=None,
            http_status=status,
        )


def _fetch_value(fetch: Any, name: str, default: Any = None) -> Any:
    if isinstance(fetch, dict):
        return fetch.get(name, default)
    return getattr(fetch, name, default)


def apply_mint_account_evidence(
    snapshot: TokenSnapshot,
    fetch: Any,
    now: datetime,
) -> TokenSnapshot:
    """Attach verified/unverified SPL mint authority evidence to a snapshot.

    RPC failures and unreviewed Token-2022 extensions remain UNKNOWN/HOLD:
    existing authority fields are marked unverified rather than trusted.
    """

    observed_now = ensure_utc(now)
    copied = snapshot.model_copy(deep=True)
    if ensure_utc(copied.fetched_at) < observed_now:
        copied.fetched_at = observed_now
    raw = dict(copied.raw) if isinstance(copied.raw, dict) else {}
    source = str(_fetch_value(fetch, "source", DEFAULT_RPC_SOURCE_NAME))
    endpoint = str(_fetch_value(fetch, "endpoint", ""))[:200]
    fetch_observed = _fetch_value(fetch, "observed_at", observed_now)
    try:
        fetch_observed_iso = to_iso(ensure_utc(fetch_observed)) if fetch_observed else to_iso(observed_now)
    except Exception:
        fetch_observed_iso = to_iso(observed_now)
    slot = _fetch_value(fetch, "slot", None)
    if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
        slot = None
    error = _fetch_value(fetch, "error", None)
    if isinstance(error, str) and error.strip():
        error = " ".join(error.split())[:240]
    else:
        error = None
    owner_program = _fetch_value(fetch, "owner_program", None)
    owner_program = owner_program.strip() if isinstance(owner_program, str) else None
    data = _fetch_value(fetch, "data", None)
    if isinstance(data, memoryview):
        data = data.tobytes()
    evidence: dict[str, Any] = {
        "mint_address": copied.token_address,
        "source": source,
        "endpoint": endpoint,
        "method": "getAccountInfo",
        "observed_at": to_iso(observed_now),
        "fetch_observed_at": fetch_observed_iso,
        "slot": slot,
        "owner_program": owner_program,
        "status": "RPC_ERROR",
        "error": error,
        "account_data_sha256": None,
        "mint_authority": None,
        "freeze_authority": None,
        "is_initialized": None,
        "has_unreviewed_extensions": None,
        "extension_bytes": None,
        "verified": False,
    }

    def mark_existing_unverified(reason: str) -> None:
        for field_name in ("mint_authority", "freeze_authority"):
            field = copied.fields.get(field_name)
            if field is not None:
                note = (field.note or "") + f"; {reason}" if field.note else reason
                copied.fields[field_name] = field.model_copy(
                    update={"verified": False, "note": note[:500]}
                )

    if error is not None:
        evidence["status"] = "RPC_ERROR"
        evidence["error"] = error
        mark_existing_unverified(f"UNVERIFIED_RPC_ERROR:{error}")
        raw["authority_evidence"] = evidence
        copied.raw = raw
        return copied
    if not isinstance(data, (bytes, bytearray)) or not owner_program:
        evidence["status"] = "RPC_ERROR"
        evidence["error"] = "RPC_MISSING_ACCOUNT_DATA"
        mark_existing_unverified("UNVERIFIED_RPC_ERROR:RPC_MISSING_ACCOUNT_DATA")
        raw["authority_evidence"] = evidence
        copied.raw = raw
        return copied
    try:
        parsed = parse_spl_mint_account(bytes(data), owner_program)
    except MintAccountParseError as exc:
        reason = " ".join(str(exc).split())[:200]
        evidence["status"] = (
            "UNSUPPORTED_OWNER_PROGRAM"
            if reason.startswith("UNSUPPORTED_OWNER_PROGRAM")
            else "PARSE_ERROR"
        )
        evidence["error"] = reason
        evidence["account_data_sha256"] = hashlib.sha256(bytes(data)).hexdigest()
        mark_existing_unverified(f"UNVERIFIED_MINT_ACCOUNT:{reason}")
        raw["authority_evidence"] = evidence
        copied.raw = raw
        return copied
    if parsed.has_unreviewed_extensions:
        status = "UNVERIFIED_TOKEN_2022_EXTENSION"
        verified = False
    elif not parsed.is_initialized:
        status = "UNINITIALIZED_MINT"
        verified = False
    else:
        status = "VERIFIED"
        verified = True
    evidence.update(
        {
            "status": status,
            "owner_program": parsed.owner_program,
            "mint_authority": parsed.mint_authority,
            "freeze_authority": parsed.freeze_authority,
            "is_initialized": parsed.is_initialized,
            "has_unreviewed_extensions": parsed.has_unreviewed_extensions,
            "extension_bytes": parsed.extension_bytes,
            "supply": parsed.supply,
            "decimals": parsed.decimals,
            "account_data_sha256": parsed.account_data_sha256,
            "verified": verified,
        }
    )
    mint_value = "revoked" if parsed.mint_authority is None else "active"
    freeze_value = "revoked" if parsed.freeze_authority is None else "active"
    for field_name, value, pubkey in (
        ("mint_authority", mint_value, parsed.mint_authority),
        ("freeze_authority", freeze_value, parsed.freeze_authority),
    ):
        note_parts = [
            f"SPL mint account authority from {source}",
            f"owner={parsed.owner_program}",
            f"authority={'REVOKED' if pubkey is None else pubkey}",
            f"slot={slot if slot is not None else 'UNKNOWN'}",
        ]
        if parsed.has_unreviewed_extensions:
            note_parts.append("TOKEN_2022_UNREVIEWED_TLV_EXTENSION")
        if not parsed.is_initialized:
            note_parts.append("UNINITIALIZED_MINT")
        copied.fields[field_name] = FieldValue(
            value=value,
            observed_at=observed_now,
            source=source,
            synthetic=bool(_fetch_value(fetch, "synthetic", False)),
            verified=verified,
            note="; ".join(note_parts)[:500],
            chain=copied.chain,
            token_address=copied.token_address,
            pair_address=copied.pair_address,
            endpoint=endpoint or None,
            raw_hash=parsed.account_data_sha256,
        )
    raw["authority_evidence"] = evidence
    copied.raw = raw
    return copied


async def fetch_mint_account_info(
    source: Any,
    mint_address: str,
    now: datetime,
) -> MintAccountFetch:
    method = getattr(source, "get_account_info", None)
    if method is None:
        method = getattr(source, "getAccountInfo", None)
    if method is None and callable(source):
        method = source
    if method is None:
        return MintAccountFetch(
            mint_address=mint_address,
            source=str(getattr(source, "name", DEFAULT_RPC_SOURCE_NAME)),
            endpoint=str(getattr(source, "endpoint", ""))[:200],
            observed_at=ensure_utc(now),
            error="RPC_SOURCE_MISSING_GET_ACCOUNT_INFO",
        )
    try:
        now_dt = ensure_utc(now or utcnow())
        try:
            result = method(mint_address, now_dt)
        except TypeError:
            result = method(mint_address)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:
        return MintAccountFetch(
            mint_address=mint_address,
            source=str(getattr(source, "name", DEFAULT_RPC_SOURCE_NAME)),
            endpoint=str(getattr(source, "endpoint", ""))[:200],
            observed_at=ensure_utc(now),
            error=f"RPC_SOURCE_ERROR:{type(exc).__name__}",
        )
    if isinstance(result, MintAccountFetch):
        return result
    if isinstance(result, dict) or hasattr(result, "__dict__"):
        try:
            observed_raw = _fetch_value(result, "observed_at", now)
            if isinstance(observed_raw, str) and observed_raw.strip():
                from memescope.models import parse_iso

                observed_value = parse_iso(observed_raw)
            else:
                observed_value = observed_raw
            owner_value = _fetch_value(
                result, "owner_program", _fetch_value(result, "owner", None)
            )
            data_value = _fetch_value(result, "data", None)
            error_value = _fetch_value(result, "error", None)
            if error_value is None:
                if isinstance(data_value, list) and len(data_value) == 2 and data_value[1] == "base64":
                    try:
                        data_value = base64.b64decode(str(data_value[0]), validate=True)
                    except Exception:
                        error_value = "RPC_INVALID_BASE64"
                        data_value = None
                elif isinstance(data_value, str):
                    try:
                        data_value = base64.b64decode(data_value, validate=True)
                    except Exception:
                        error_value = "RPC_INVALID_BASE64"
                        data_value = None
            return MintAccountFetch(
                mint_address=str(_fetch_value(result, "mint_address", mint_address)),
                source=str(
                    _fetch_value(
                        result, "source", getattr(source, "name", DEFAULT_RPC_SOURCE_NAME)
                    )
                ),
                endpoint=str(
                    _fetch_value(result, "endpoint", getattr(source, "url", ""))
                )[:200],
                observed_at=ensure_utc(observed_value),
                owner_program=owner_value if isinstance(owner_value, str) else None,
                data=data_value if isinstance(data_value, (bytes, bytearray)) else None,
                slot=_fetch_value(result, "slot", None),
                error=error_value if isinstance(error_value, str) else None,
                http_status=_fetch_value(result, "http_status", None),
                synthetic=bool(_fetch_value(result, "synthetic", False)),
            )
        except Exception:
            pass
    return MintAccountFetch(
        mint_address=mint_address,
        source=str(getattr(source, "name", DEFAULT_RPC_SOURCE_NAME)),
        endpoint=str(getattr(source, "url", ""))[:200],
        observed_at=ensure_utc(now),
        error="RPC_INVALID_SOURCE_RESULT",
    )


parse_mint_account = parse_spl_mint_account
parse_spl_mint = parse_spl_mint_account
parse_mint = parse_spl_mint_account
parse_mint_account_data = parse_spl_mint_account
decode_spl_mint_account = parse_spl_mint_account
SolanaRpcSource = SolanaRpcGetAccountInfoSource
SolanaRpcAccountSource = SolanaRpcGetAccountInfoSource
SolanaGetAccountInfoSource = SolanaRpcGetAccountInfoSource
SolanaRpcAccountInfoSource = SolanaRpcGetAccountInfoSource
RpcGetAccountInfoSource = SolanaRpcGetAccountInfoSource
MintAccountSource = GetAccountInfoSource
MintAuthoritySource = GetAccountInfoSource
