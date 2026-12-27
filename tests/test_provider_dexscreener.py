from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from memescope.config import DexScreenerConfig
from memescope.providers.dexscreener import DexScreenerReadOnlyProvider
from memescope.providers.demo import demo_address
from memescope.risk import RiskEngine
from tests.helpers import FIXED_NOW


def provider():
    return DexScreenerReadOnlyProvider(
        base_url="https://api.dexscreener.com",
        timeout_seconds=3.0,
        search_queries=["SOL/USDC"],
        chains=["solana"],
    )


def pair_payload():
    return {
        "chainId": "solana",
        "dexId": "raydium",
        "url": "https://dexscreener.com/solana/example",
        "pairAddress": demo_address("ReadOnlyPair"),
        "baseToken": {"address": demo_address("ReadOnlyToken"), "name": "Read Only Fixture", "symbol": "ROF"},
        "quoteToken": {"address": demo_address("ReadOnlyQuote"), "name": "USD Coin", "symbol": "USDC"},
        "priceUsd": "0.00042",
        "txns": {"h24": {"buys": 10, "sells": 8}},
        "volume": {"h24": 5000.0},
        "liquidity": {"usd": 20000.0},
        "pairCreatedAt": int((FIXED_NOW - timedelta(hours=1)).timestamp() * 1000),
    }


def test_read_only_market_mapping_supplies_no_claimed_security_fields(config):
    snapshot = provider()._map_pair(pair_payload(), "solana", FIXED_NOW)
    assert snapshot.synthetic is False
    assert snapshot.source == "dexscreener_readonly"
    assert set(snapshot.fields) == {
        "price_usd", "liquidity_usd", "volume_24h_usd", "buys_24h", "sells_24h", "pair_created_at"
    }
    for absent in (
        "mint_authority", "freeze_authority", "lp_lock_verifiable", "top10_holder_pct",
        "unique_wallets", "wash_trade_repeat_ratio", "estimated_price_impact_pct",
    ):
        assert absent not in snapshot.fields
    assert "mint_authority" in snapshot.raw["missing_security_fields"]
    assert all(field.verified for field in snapshot.fields.values())
    assert all(field.synthetic is False for field in snapshot.fields.values())

    decision = RiskEngine(config).assess(snapshot, FIXED_NOW)
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert "mint_authority" in decision.missing_critical
    assert "top10_holder_pct" in decision.missing_critical
    assert "lp_lock_verifiable" in decision.missing_critical
    assert "CRITICAL_FIELD_UNKNOWN" in decision.reasons


def test_invalid_market_numbers_are_omitted_not_coerced():
    pair = pair_payload()
    pair["priceUsd"] = "not-a-number"
    pair["liquidity"] = {"usd": -10}
    pair["volume"] = {"h24": None}
    pair["txns"] = {"h24": {"buys": "NaN", "sells": True}}
    snapshot = provider()._map_pair(pair, "solana", FIXED_NOW)
    assert "price_usd" not in snapshot.fields
    assert "liquidity_usd" not in snapshot.fields
    assert "volume_24h_usd" not in snapshot.fields
    assert "buys_24h" not in snapshot.fields
    assert "sells_24h" not in snapshot.fields


def test_malformed_pair_identity_is_rejected():
    pair = pair_payload()
    pair.pop("baseToken")
    with pytest.raises(ValueError):
        provider()._map_pair(pair, "solana", FIXED_NOW)


def test_dexscreener_requires_https():
    with pytest.raises(ValidationError, match="https"):
        DexScreenerConfig(base_url="http://api.dexscreener.com")
