from __future__ import annotations

import base64
import hashlib
import inspect
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from memescope.config import _validate_https_base_url
from memescope.models import FieldValue, TokenSnapshot, ensure_utc, to_iso, utcnow

SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SUPPORTED_MINT_OWNERS = {SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID}
SPL_MINT_ACCOUNT_SIZE = 82
TOKEN_2022_BASE_ACCOUNT_SIZE = 165
TOKEN_2022_ACCOUNT_TYPE_OFFSET = TOKEN_2022_BASE_ACCOUNT_SIZE
TOKEN_2022_TLV_OFFSET = TOKEN_2022_BASE_ACCOUNT_SIZE + 1
TOKEN_2022_MINT_ACCOUNT_TYPE = 1
TOKEN_2022_EXTENSION_NAMES = {
    1: "TransferFeeConfig",
    2: "TransferFeeAmount",
    3: "MintCloseAuthority",
    4: "ConfidentialTransferMint",
    5: "ConfidentialTransferAccount",
    6: "DefaultAccountState",
    7: "ImmutableOwner",
    8: "MemoTransfer",
    9: "NonTransferable",
    10: "InterestBearingConfig",
    11: "CpiGuard",
    12: "PermanentDelegate",
    13: "NonTransferableAccount",
    14: "TransferHook",
    15: "TransferHookAccount",
    16: "ConfidentialTransferFeeConfig",
    17: "ConfidentialTransferFeeAmount",
    18: "MetadataPointer",
    19: "TokenMetadata",
    20: "GroupPointer",
    21: "TokenGroup",
    22: "GroupMemberPointer",
    23: "TokenGroupMember",
    24: "ConfidentialMintBurn",
    25: "ScaledUiAmount",
    26: "Pausable",
    27: "PausableAccount",
    28: "PermissionedBurn",
}
TOKEN_2022_MINT_EXTENSION_IDS = frozenset(
    {1, 3, 4, 6, 9, 10, 12, 14, 16, 18, 19, 20, 21, 22, 23, 24, 25, 26, 28}
)
# These metadata-only extensions have separate pointer/update authorities. This
# allowlist is only for reading the base mint/freeze authority fields; it does
# not assess metadata mutability or the metadata authority values themselves.
TOKEN_2022_AUTHORITY_REVIEWED_EXTENSION_IDS = frozenset({18, 19})
SAFE_RPC_ENDPOINT_LABEL = "configured_rpc"
DEFAULT_RPC_SOURCE_NAME = SAFE_RPC_ENDPOINT_LABEL
RPC_REQUEST_ID = 1
_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_RPC_USER_AGENT = "MemeScopePaperLab/0.2 (read-only; Solana getAccountInfo)"
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>()\[\],;]+", re.IGNORECASE)
_REDACT_SENTINEL = "\uE000\uE001"
_HTTPX_LOGGER = logging.getLogger("httpx")


class MintAccountParseError(ValueError):
    """Raised when a mint account cannot be validated safely."""


def safe_rpc_origin(value: str) -> str:
    """Return scheme://host[:port] for in-memory use only (never persist/log)."""

    text = str(value or "").strip()
    if not text or "://" not in text:
        return ""
    try:
        parsed = urlsplit(text)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not hostname:
        return ""
    host = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
    if port is not None and port != 443:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def safe_endpoint_label(value: Any = None, *, default: str = SAFE_RPC_ENDPOINT_LABEL) -> str:
    """Return the fixed credential-free endpoint label persisted for RPC evidence."""

    return SAFE_RPC_ENDPOINT_LABEL


def safe_source_label(value: Any, *, default: str = DEFAULT_RPC_SOURCE_NAME) -> str:
    """Persistable provider label that cannot carry a hostname or credential path."""

    text = str(value or "").strip()
    if not text:
        return (default or SAFE_RPC_ENDPOINT_LABEL)[:80]
    if (
        "://" in text
        or any(char in text for char in "/?#@: ")
        or "." in text
        or len(text) > 80
    ):
        return (default or SAFE_RPC_ENDPOINT_LABEL)[:80]
    return text[:80]


def _url_secret_tokens(raw_url: str | None) -> list[str]:
    text = str(raw_url or "").strip()
    if not text or "://" not in text:
        return []
    try:
        parsed = urlsplit(text)
    except ValueError:
        return [text]
    tokens: set[str] = {text}
    for candidate in (
        parsed.netloc,
        parsed.hostname,
        parsed.username,
        parsed.password,
        parsed.path,
        parsed.query,
        parsed.fragment,
    ):
        if candidate:
            tokens.add(str(candidate))
    hostname = parsed.hostname or ""
    for part in hostname.split("."):
        if len(part) >= 2:
            tokens.add(part)
    for part in (parsed.netloc or "").split("@"):
        for piece in part.split(":"):
            if len(piece) >= 2:
                tokens.add(piece)
    for segment in (parsed.path or "").split("/"):
        if len(segment) >= 2:
            tokens.add(segment)
    for piece in (parsed.query or "").replace(";", "&").split("&"):
        if piece:
            tokens.add(piece)
        if "=" in piece:
            key, value = piece.split("=", 1)
            if len(key) >= 2:
                tokens.add(key)
            if len(value) >= 2:
                tokens.add(value)
    if parsed.fragment:
        tokens.add(str(parsed.fragment))
    return sorted(
        (token for token in tokens if token and token != SAFE_RPC_ENDPOINT_LABEL),
        key=len,
        reverse=True,
    )


def redact_url_secrets(
    value: Any,
    *,
    raw_url: str | None = None,
    label: str = SAFE_RPC_ENDPOINT_LABEL,
) -> str:
    """Remove raw URL/host/path/query/userinfo secrets from persisted error text."""

    text = str(value or "")
    for token in _url_secret_tokens(raw_url):
        if token in text:
            text = text.replace(token, _REDACT_SENTINEL)
    text = _URL_IN_TEXT_RE.sub(_REDACT_SENTINEL, text)
    return text.replace(_REDACT_SENTINEL, label)


def redact_endpoint_urls(value: Any, *, origin: str = "") -> str:
    """Backwards-compatible wrapper that always redacts to the fixed label."""

    return redact_url_secrets(value)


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
    extension_type_ids: tuple[int, ...]
    extension_types: tuple[str, ...]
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


def _parse_token_2022_extension_types(raw: bytes) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """Read TLV type IDs only; extension values remain uninterpreted and untrusted."""

    if len(raw) < TOKEN_2022_TLV_OFFSET:
        raise MintAccountParseError("TOKEN_2022_EXTENSIONS_MISSING_ACCOUNT_TYPE")
    if any(raw[SPL_MINT_ACCOUNT_SIZE:TOKEN_2022_ACCOUNT_TYPE_OFFSET]):
        raise MintAccountParseError("TOKEN_2022_NONZERO_MINT_PADDING")
    account_type = raw[TOKEN_2022_ACCOUNT_TYPE_OFFSET]
    if account_type != TOKEN_2022_MINT_ACCOUNT_TYPE:
        raise MintAccountParseError(f"TOKEN_2022_INVALID_ACCOUNT_TYPE:{account_type}")

    tlv = raw[TOKEN_2022_TLV_OFFSET:]
    ids: list[int] = []
    names: list[str] = []
    seen: set[int] = set()
    offset = 0
    while offset < len(tlv):
        remaining = len(tlv) - offset
        if remaining == 1:
            if tlv[offset] == 0:
                break
            raise MintAccountParseError("TOKEN_2022_TRUNCATED_TLV_TYPE")
        extension_type_id = int.from_bytes(tlv[offset : offset + 2], "little")
        if extension_type_id == 0:
            if any(tlv[offset:]):
                raise MintAccountParseError("TOKEN_2022_INVALID_UNINITIALIZED_PADDING")
            break
        if remaining < 4:
            raise MintAccountParseError("TOKEN_2022_TRUNCATED_TLV_HEADER")
        if extension_type_id in seen:
            raise MintAccountParseError(
                f"TOKEN_2022_DUPLICATE_EXTENSION_TYPE:{extension_type_id}"
            )
        if (
            extension_type_id in TOKEN_2022_EXTENSION_NAMES
            and extension_type_id not in TOKEN_2022_MINT_EXTENSION_IDS
        ):
            raise MintAccountParseError(
                f"TOKEN_2022_NON_MINT_EXTENSION:{extension_type_id}"
            )
        value_length = int.from_bytes(tlv[offset + 2 : offset + 4], "little")
        value_end = offset + 4 + value_length
        if value_end > len(tlv):
            raise MintAccountParseError("TOKEN_2022_TRUNCATED_TLV_VALUE")
        if extension_type_id == 18 and value_length != 64:
            raise MintAccountParseError("TOKEN_2022_INVALID_METADATA_POINTER_LENGTH")
        if extension_type_id == 19 and value_length == 0:
            raise MintAccountParseError("TOKEN_2022_INVALID_TOKEN_METADATA_LENGTH")
        seen.add(extension_type_id)
        ids.append(extension_type_id)
        names.append(
            TOKEN_2022_EXTENSION_NAMES.get(
                extension_type_id, f"UNKNOWN_EXTENSION_{extension_type_id}"
            )
        )
        offset = value_end
    return tuple(ids), tuple(names)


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
    extension_type_ids: tuple[int, ...] = ()
    extension_types: tuple[str, ...] = ()
    if extension_bytes > 0:
        extension_type_ids, extension_types = _parse_token_2022_extension_types(raw)
    has_unreviewed_extensions = bool(extension_bytes) and (
        not extension_type_ids
        or any(
            extension_type_id not in TOKEN_2022_AUTHORITY_REVIEWED_EXTENSION_IDS
            for extension_type_id in extension_type_ids
        )
        or (19 in extension_type_ids and 18 not in extension_type_ids)
    )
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
        extension_type_ids=extension_type_ids,
        extension_types=extension_types,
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


async def _post_without_httpx_url_logging(
    client: httpx.AsyncClient,
    url: str,
    *,
    json_body: dict[str, Any],
) -> httpx.Response:
    """Keep credential-bearing RPC URLs out of HTTP client request logs."""

    loggers = (_HTTPX_LOGGER, logging.getLogger("httpcore"))
    previous_levels: list[tuple[logging.Logger, int]] = []
    for logger in loggers:
        previous = logger.level
        if previous == logging.NOTSET or previous <= logging.INFO:
            logger.setLevel(logging.WARNING)
            previous_levels.append((logger, previous))
    try:
        return await client.post(url, json=json_body)
    finally:
        for logger, previous in previous_levels:
            logger.setLevel(previous)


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
            raise ValueError("mint authority RPC URL must be explicitly configured")
        self.url = _validate_https_base_url(url)
        self.origin = safe_rpc_origin(self.url)
        self.endpoint = SAFE_RPC_ENDPOINT_LABEL
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport

    def __repr__(self) -> str:
        return f"SolanaRpcGetAccountInfoSource(endpoint={SAFE_RPC_ENDPOINT_LABEL!r})"

    def _sanitize_rpc_message(self, message: Any) -> str:
        text = redact_url_secrets(message, raw_url=self.url)
        return " ".join(text.split())[:120]

    async def get_account_info(self, mint_address: str, now: datetime | None = None) -> MintAccountFetch:
        observed_at = ensure_utc(now or utcnow())
        address = str(mint_address or "").strip()
        base = {
            "mint_address": address,
            "source": self.name,
            "endpoint": self.endpoint,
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
            "id": RPC_REQUEST_ID,
            "method": "getAccountInfo",
            "params": [address, {"encoding": "base64", "commitment": "finalized"}],
        }
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await _post_without_httpx_url_logging(
                    client, self.url, json_body=body
                )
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
        if payload.get("jsonrpc") != "2.0":
            return MintAccountFetch(
                **base, error="RPC_INVALID_JSONRPC_VERSION", http_status=status
            )
        response_id = payload.get("id")
        if type(response_id) is not int or response_id != RPC_REQUEST_ID:
            return MintAccountFetch(**base, error="RPC_ID_MISMATCH", http_status=status)
        rpc_error = payload.get("error")
        if rpc_error is not None:
            code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
            message = rpc_error.get("message") if isinstance(rpc_error, dict) else str(rpc_error)
            safe_message = self._sanitize_rpc_message(message)
            return MintAccountFetch(
                **base,
                error=(
                    f"RPC_ERROR:{code}:{safe_message}"
                    if code is not None
                    else f"RPC_ERROR:{safe_message}"
                ),
                http_status=status,
            )
        if "result" not in payload:
            return MintAccountFetch(**base, error="RPC_MISSING_RESULT", http_status=status)
        result = payload.get("result")
        if not isinstance(result, dict):
            return MintAccountFetch(**base, error="RPC_INVALID_RESULT", http_status=status)
        context = result.get("context")
        if not isinstance(context, dict):
            return MintAccountFetch(**base, error="RPC_MISSING_CONTEXT", http_status=status)
        raw_slot = context.get("slot")
        if isinstance(raw_slot, bool) or not isinstance(raw_slot, int) or raw_slot < 0:
            return MintAccountFetch(**base, error="RPC_INVALID_SLOT", http_status=status)
        slot = raw_slot
        if "value" not in result:
            return MintAccountFetch(
                **base, error="RPC_MISSING_VALUE", http_status=status, slot=slot
            )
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
        owner = owner.strip()
        if owner not in SUPPORTED_MINT_OWNERS:
            return MintAccountFetch(
                **base, error="RPC_UNSUPPORTED_OWNER_PROGRAM", http_status=status, slot=slot
            )
        data_field = value.get("data")
        if not (
            isinstance(data_field, list)
            and len(data_field) == 2
            and data_field[1] == "base64"
            and isinstance(data_field[0], str)
        ):
            return MintAccountFetch(
                **base, error="RPC_INVALID_ACCOUNT_DATA", http_status=status, slot=slot
            )
        try:
            data_bytes = base64.b64decode(data_field[0], validate=True)
        except Exception:
            return MintAccountFetch(
                **base, error="RPC_INVALID_BASE64", http_status=status, slot=slot
            )
        executable = value.get("executable")
        if not isinstance(executable, bool):
            return MintAccountFetch(
                **base, error="RPC_INVALID_EXECUTABLE", http_status=status, slot=slot
            )
        if executable is not False:
            return MintAccountFetch(
                **base, error="RPC_ACCOUNT_EXECUTABLE", http_status=status, slot=slot
            )
        space = value.get("space")
        if isinstance(space, bool) or not isinstance(space, int) or space < 0:
            return MintAccountFetch(
                **base, error="RPC_INVALID_SPACE", http_status=status, slot=slot
            )
        if space != len(data_bytes):
            return MintAccountFetch(
                **base, error="RPC_SPACE_MISMATCH", http_status=status, slot=slot
            )
        return MintAccountFetch(
            **base,
            owner_program=owner,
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
    """Attach verified/unverified SPL mint/freeze authority evidence to a snapshot.

    RPC failures and unreviewed Token-2022 extensions remain UNKNOWN/HOLD.
    MetadataPointer/TokenMetadata are allowlisted only for the base mint/freeze
    fields; their own authorities and mutable metadata are not evaluated here.
    """

    observed_now = ensure_utc(now)
    copied = snapshot.model_copy(deep=True)
    if ensure_utc(copied.fetched_at) < observed_now:
        copied.fetched_at = observed_now
    raw = dict(copied.raw) if isinstance(copied.raw, dict) else {}
    source = safe_source_label(
        _fetch_value(fetch, "source", DEFAULT_RPC_SOURCE_NAME),
        default=DEFAULT_RPC_SOURCE_NAME,
    )
    raw_endpoint_value = _fetch_value(fetch, "endpoint", "")
    raw_endpoint = str(raw_endpoint_value) if isinstance(raw_endpoint_value, str) else ""
    endpoint = SAFE_RPC_ENDPOINT_LABEL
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
        error = redact_url_secrets(
            " ".join(error.split()),
            raw_url=raw_endpoint if "://" in raw_endpoint else None,
        )[:240]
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
        "extension_type_ids": None,
        "extension_types": None,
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
    elif parsed.extension_type_ids:
        status = "VERIFIED_MINT_FREEZE_WITH_METADATA_EXTENSIONS"
        verified = True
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
            "extension_type_ids": list(parsed.extension_type_ids),
            "extension_types": list(parsed.extension_types),
            "authority_verification_scope": "MINT_FREEZE_ONLY",
            "metadata_extension_authorities_assessed": False
            if any(extension_type_id in {18, 19} for extension_type_id in parsed.extension_type_ids)
            else None,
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
        elif parsed.extension_type_ids:
            note_parts.append("METADATA_EXTENSIONS_ALLOWLISTED_FOR_MINT_FREEZE_ONLY")
            note_parts.append("METADATA_POINTER_AND_UPDATE_AUTHORITIES_NOT_ASSESSED")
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
    fallback_source = safe_source_label(
        getattr(source, "name", DEFAULT_RPC_SOURCE_NAME),
        default=DEFAULT_RPC_SOURCE_NAME,
    )
    fallback_endpoint = SAFE_RPC_ENDPOINT_LABEL
    method = getattr(source, "get_account_info", None)
    if method is None:
        method = getattr(source, "getAccountInfo", None)
    if method is None and callable(source):
        method = source
    if method is None:
        return MintAccountFetch(
            mint_address=mint_address,
            source=fallback_source,
            endpoint=fallback_endpoint,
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
            source=fallback_source,
            endpoint=fallback_endpoint,
            observed_at=ensure_utc(now),
            error=f"RPC_SOURCE_ERROR:{type(exc).__name__}",
        )
    if isinstance(result, MintAccountFetch):
        raw_result_endpoint = str(result.endpoint or "")
        safe_fetch_source = safe_source_label(result.source, default=fallback_source)
        safe_fetch_endpoint = SAFE_RPC_ENDPOINT_LABEL
        safe_fetch_error = (
            redact_url_secrets(
                result.error,
                raw_url=raw_result_endpoint if "://" in raw_result_endpoint else None,
            )[:240]
            if isinstance(result.error, str) and result.error.strip()
            else result.error
        )
        return MintAccountFetch(
            mint_address=result.mint_address,
            source=safe_fetch_source,
            endpoint=safe_fetch_endpoint,
            observed_at=result.observed_at,
            owner_program=result.owner_program,
            data=result.data,
            slot=result.slot,
            error=safe_fetch_error,
            http_status=result.http_status,
            synthetic=result.synthetic,
        )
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
            raw_result_endpoint_value = _fetch_value(
                result,
                "endpoint",
                _fetch_value(result, "origin", None)
                or getattr(source, "origin", None)
                or getattr(source, "endpoint", None)
                or getattr(source, "url", ""),
            )
            raw_result_endpoint = (
                str(raw_result_endpoint_value)
                if isinstance(raw_result_endpoint_value, str)
                else ""
            )
            result_endpoint_label = SAFE_RPC_ENDPOINT_LABEL
            result_source_label = safe_source_label(
                _fetch_value(result, "source", fallback_source),
                default=fallback_source,
            )
            result_error = error_value if isinstance(error_value, str) else None
            if isinstance(result_error, str) and result_error.strip():
                result_error = redact_url_secrets(
                    result_error,
                    raw_url=raw_result_endpoint if "://" in raw_result_endpoint else None,
                )[:240]
            return MintAccountFetch(
                mint_address=str(_fetch_value(result, "mint_address", mint_address)),
                source=result_source_label,
                endpoint=result_endpoint_label,
                observed_at=ensure_utc(observed_value),
                owner_program=owner_value if isinstance(owner_value, str) else None,
                data=data_value if isinstance(data_value, (bytes, bytearray)) else None,
                slot=_fetch_value(result, "slot", None),
                error=result_error,
                http_status=_fetch_value(result, "http_status", None),
                synthetic=bool(_fetch_value(result, "synthetic", False)),
            )
        except Exception:
            pass
    return MintAccountFetch(
        mint_address=mint_address,
        source=fallback_source,
        endpoint=fallback_endpoint,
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
