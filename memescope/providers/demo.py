from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from memescope.models import FieldValue, TokenSnapshot, ensure_utc, to_iso
from memescope.providers.base import ProviderBatch

BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def demo_address(label: str, length: int = 44) -> str:
    cleaned = "".join(char for char in label if char in BASE58_ALPHABET)
    if not cleaned:
        cleaned = "Synthetic"
    return (cleaned + "1" * length)[:length]


def _field(
    value: Any,
    now: datetime,
    *,
    offset_seconds: int = 0,
    note: str | None = None,
) -> FieldValue:
    return FieldValue(
        value=value,
        observed_at=ensure_utc(now) - timedelta(seconds=offset_seconds),
        source="synthetic_fixture",
        synthetic=True,
        verified=True,
        note=note,
    )


def _base_fields(now: datetime) -> dict[str, Any]:
    return {
        "price_usd": 0.00042,
        "liquidity_usd": 42000.0,
        "volume_24h_usd": 68000.0,
        "pair_created_at": to_iso(ensure_utc(now) - timedelta(hours=2)),
        "mint_authority": "revoked",
        "freeze_authority": "revoked",
        "lp_lock_verifiable": True,
        "lp_locked_usd": 32000.0,
        "lp_burned_usd": 5000.0,
        "top10_holder_pct": 28.4,
        "top1_holder_pct": 7.1,
        "buys_24h": 410,
        "sells_24h": 380,
        "unique_wallets": 320,
        "wash_trade_repeat_ratio": 0.42,
        "estimated_price_impact_pct": 0.65,
        "creator_history_verified": True,
        "creator_link_verified": True,
        "creator_prior_rugs": 0,
    }


def _asset_fields(now: datetime) -> dict[str, Any]:
    fields = {
        "price_usd": 0.00138,
        "liquidity_usd": 36000.0,
        "volume_24h_usd": 51000.0,
        "pair_created_at": to_iso(ensure_utc(now) - timedelta(hours=3)),
        "mint_authority": "revoked",
        "freeze_authority": "revoked",
        "lp_lock_verifiable": True,
        "lp_locked_usd": 30000.0,
        "lp_burned_usd": 0.0,
        "top10_holder_pct": 30.0,
        "top1_holder_pct": 8.4,
        "buys_24h": 300,
        "sells_24h": 290,
        "unique_wallets": 240,
        "wash_trade_repeat_ratio": 0.4,
        "estimated_price_impact_pct": 1.1,
        "creator_history_verified": True,
        "creator_link_verified": True,
        "creator_prior_rugs": 0,
    }
    return fields


def build_demo_snapshots(now: datetime | None = None, stale_after_seconds: int = 120) -> list[TokenSnapshot]:
    """Deterministic synthetic scenarios covering pass, hold, and reject paths."""

    now = ensure_utc(now or datetime.now(timezone.utc))
    scenarios: list[dict[str, Any]] = []

    def add(
        key: str,
        symbol: str,
        name: str,
        overrides: dict[str, Any] | None = None,
        *,
        remove: tuple[str, ...] = (),
        age_seconds: int = 0,
        base: str = "base",
    ) -> None:
        raw = _base_fields(now) if base == "base" else _asset_fields(now)
        if overrides:
            raw.update(overrides)
        fields = {
            field_name: _field(value, now, offset_seconds=age_seconds)
            for field_name, value in raw.items()
            if field_name not in remove
        }
        scenarios.append(
            {
                "token_address": demo_address(f"SynthToken{key}"),
                "pair_address": demo_address(f"SynthPair{key}"),
                "symbol": symbol,
                "name": name,
                "fields": fields,
                "age_seconds": age_seconds,
            }
        )

    add("Good", "SYN-GOOD", "Synthetic Balanced Fixture")
    add(
        "Concentrated",
        "SYN-CONC",
        "Synthetic Concentrated Fixture",
        {"top10_holder_pct": 71.5, "top1_holder_pct": 38.0},
    )
    add(
        "New",
        "SYN-NEW",
        "Synthetic Very New Fixture",
        {
            "pair_created_at": to_iso(now - timedelta(seconds=90)),
            "liquidity_usd": 9000.0,
            "unique_wallets": 12,
            "buys_24h": 80,
            "sells_24h": 15,
        },
    )
    add(
        "UnverifiedLp",
        "SYN-LP-UNK",
        "Synthetic Unverifiable LP Fixture",
        {"lp_lock_verifiable": False},
        remove=("lp_locked_usd", "lp_burned_usd"),
    )
    add(
        "MissingHolder",
        "SYN-NOHOLDER",
        "Synthetic Missing Holder Fixture",
        remove=("top10_holder_pct",),
    )
    add(
        "Stale",
        "SYN-STALE",
        "Synthetic Stale Fixture",
        age_seconds=stale_after_seconds + 300,
    )
    add(
        "Wash",
        "SYN-WASH",
        "Synthetic Wash Heuristic Fixture",
        {
            "liquidity_usd": 18000.0,
            "volume_24h_usd": 900000.0,
            "buys_24h": 900,
            "sells_24h": 55,
            "unique_wallets": 14,
            "wash_trade_repeat_ratio": 0.82,
            "estimated_price_impact_pct": 8.5,
        },
        remove=("creator_history_verified", "creator_link_verified", "creator_prior_rugs"),
    )
    add(
        "ActiveAuthority",
        "SYN-RUG",
        "Synthetic Active Authority Fixture",
        {"mint_authority": "active", "freeze_authority": "active"},
    )
    add(
        "LowScore",
        "SYN-LOW",
        "Synthetic Low Score Fixture",
        {
            "mint_authority": "active",
            "lp_locked_usd": 19000.0,
            "top10_holder_pct": 34.0,
            "top1_holder_pct": 11.0,
            "unique_wallets": 17,
            "wash_trade_repeat_ratio": 0.6,
            "volume_24h_usd": 190000.0,
            "buys_24h": 180,
            "sells_24h": 160,
            "estimated_price_impact_pct": 4.6,
        },
        remove=("creator_history_verified", "creator_link_verified", "creator_prior_rugs"),
    )

    snapshots: list[TokenSnapshot] = []
    for scenario in scenarios:
        fields = scenario["fields"]
        observed_values = [field.observed_at for field in fields.values()]
        observed_at = max(observed_values) if observed_values else now
        snapshots.append(
            TokenSnapshot(
                chain="solana",
                token_address=scenario["token_address"],
                pair_address=scenario["pair_address"],
                symbol=scenario["symbol"],
                name=scenario["name"],
                source="synthetic_fixture",
                synthetic=True,
                observed_at=observed_at,
                fetched_at=now,
                fields=fields,
                raw={
                    "fixture_id": scenario["symbol"],
                    "synthetic": True,
                    "note": "Deterministic demo fixture; not market data.",
                },
            )
        )
    return snapshots


class DemoProvider:
    name = "synthetic_demo"
    synthetic = True

    async def fetch(self, chain: str, limit: int, now: datetime) -> ProviderBatch:
        snapshots = build_demo_snapshots(now=now)
        selected = [snapshot for snapshot in snapshots if snapshot.chain == chain][:limit]
        return ProviderBatch(
            snapshots=selected,
            errors=[],
            source=self.name,
            synthetic=True,
            requests_used=1,
        )
