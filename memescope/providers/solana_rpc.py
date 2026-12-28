"""Compatibility re-exports for the optional read-only Solana RPC source."""

from memescope.solana_mint import (
    DEFAULT_RPC_SOURCE_NAME,
    SAFE_RPC_ENDPOINT_LABEL,
    SPL_MINT_ACCOUNT_SIZE,
    SPL_TOKEN_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    GetAccountInfoSource,
    MintAccountFetch,
    MintAccountParseError,
    ParsedMintAccount,
    SolanaRpcGetAccountInfoSource,
    SolanaRpcAccountInfoSource,
    SolanaRpcAccountSource,
    SolanaRpcSource,
    SolanaGetAccountInfoSource,
    apply_mint_account_evidence,
    base58_encode,
    decode_spl_mint_account,
    fetch_mint_account_info,
    parse_mint_account_data,
    parse_spl_mint_account,
)

MintAccountSource = GetAccountInfoSource
MintAuthoritySource = GetAccountInfoSource
SolanaRpcSource = SolanaRpcGetAccountInfoSource

__all__ = [
    "DEFAULT_RPC_SOURCE_NAME",
    "SAFE_RPC_ENDPOINT_LABEL",
    "SPL_MINT_ACCOUNT_SIZE",
    "SPL_TOKEN_PROGRAM_ID",
    "TOKEN_2022_PROGRAM_ID",
    "GetAccountInfoSource",
    "MintAccountFetch",
    "MintAccountParseError",
    "MintAccountSource",
    "MintAuthoritySource",
    "ParsedMintAccount",
    "SolanaRpcGetAccountInfoSource",
    "SolanaRpcSource",
    "apply_mint_account_evidence",
    "base58_encode",
    "fetch_mint_account_info",
    "parse_spl_mint_account",
]
