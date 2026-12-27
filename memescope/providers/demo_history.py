from __future__ import annotations

from datetime import datetime, timedelta, timezone

from memescope.models import FieldValue, HistoricalBar, TokenSnapshot, ensure_utc, to_iso
from memescope.providers.demo import _base_fields, _field, demo_address


def _history_snapshot(
    *,
    timestamp: datetime,
    start: datetime,
    token_address: str,
    pair_address: str,
    symbol: str,
    name: str,
    price: float,
    overrides: dict[str, object],
) -> TokenSnapshot:
    values = _base_fields(start)
    values["pair_created_at"] = to_iso(start - timedelta(hours=6))
    values["price_usd"] = price
    values.update(overrides)
    fields: dict[str, FieldValue] = {
        key: _field(value, timestamp, note="Synthetic historical fixture; not archived market data")
        for key, value in values.items()
    }
    return TokenSnapshot(
        chain="solana",
        token_address=token_address,
        pair_address=pair_address,
        symbol=symbol,
        name=name,
        source="synthetic_history",
        synthetic=True,
        observed_at=timestamp,
        fetched_at=timestamp,
        fields=fields,
        raw={
            "synthetic": True,
            "history": True,
            "note": "Deterministic timestamped fixture for backtester tests only.",
        },
    )


def build_demo_history(end: datetime | None = None, bars: int = 120) -> list[HistoricalBar]:
    """Return intentionally out-of-order synthetic bars; consumers must sort them.

    Scenario order by score (one-position limit):
      1. HIST-STOP enters, rises, then falls through its paper stop-loss.
      2. After cooldown, HIST-RISK enters, rises, then fails closed on risk data.
      3. After cooldown, HIST-HOLD enters and is liquidated at end-of-data.
    """

    end = ensure_utc(end or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    start = end - timedelta(minutes=bars)
    definitions = [
        {
            "key": "Stop",
            "symbol": "HIST-STOP",
            "name": "Synthetic Historical Stop-Loss Fixture",
            "initial": 0.00100,
            "rise": 0.0018,
            "late_rise": -0.014,
            "late_from": 20,
            "reject_from": 38,
            "reject_overrides": {"top10_holder_pct": 61.0, "top1_holder_pct": 25.0, "unique_wallets": 8},
            "initial_overrides": {"top10_holder_pct": 18.0, "top1_holder_pct": 5.0},
        },
        {
            "key": "RiskExit",
            "symbol": "HIST-RISK",
            "name": "Synthetic Historical Deterioration Fixture",
            "initial": 0.00120,
            "rise": 0.0022,
            "late_rise": 0.0005,
            "late_from": 20,
            "reject_from": 72,
            "reject_overrides": {"top10_holder_pct": 66.0, "top1_holder_pct": 27.0, "unique_wallets": 9},
            "initial_overrides": {"top10_holder_pct": 24.0, "top1_holder_pct": 6.5, "unique_wallets": 420},
        },
        {
            "key": "Hold",
            "symbol": "HIST-HOLD",
            "name": "Synthetic Historical Hold Fixture",
            "initial": 0.00150,
            "rise": 0.0012,
            "late_rise": 0.0010,
            "late_from": 20,
            "reject_from": bars + 1,
            "reject_overrides": {},
            "initial_overrides": {},
        },
    ]

    generated: list[HistoricalBar] = []
    for definition in definitions:
        key = str(definition["key"])
        symbol = str(definition["symbol"])
        name = str(definition["name"])
        token_address = demo_address(f"SynthHist{key}")
        pair_address = demo_address(f"SynthHistPair{key}")
        initial = float(definition["initial"])
        rise = float(definition["rise"])
        late_rise = float(definition["late_rise"])
        late_from = int(definition["late_from"])
        reject_from = int(definition["reject_from"])
        reject_overrides = dict(definition["reject_overrides"])
        initial_overrides = dict(definition["initial_overrides"])

        price = initial
        for index in range(bars):
            timestamp = start + timedelta(minutes=index + 1)
            open_price = price
            rate = rise if index < late_from else late_rise
            price = max(0.000001, price * (1.0 + rate))
            close_price = price
            overrides = dict(initial_overrides)
            if index >= reject_from:
                overrides.update(reject_overrides)
            snapshot = _history_snapshot(
                timestamp=timestamp,
                start=start,
                token_address=token_address,
                pair_address=pair_address,
                symbol=symbol,
                name=name,
                price=close_price,
                overrides=overrides,
            )
            generated.append(
                HistoricalBar(
                    timestamp=timestamp,
                    chain="solana",
                    token_address=token_address,
                    pair_address=pair_address,
                    symbol=symbol,
                    open=open_price,
                    high=max(open_price, close_price) * 1.0015,
                    low=min(open_price, close_price) * 0.9985,
                    close=close_price,
                    snapshot=snapshot,
                    source="synthetic_history",
                    synthetic=True,
                )
            )

    # Deliberately shuffle deterministically so tests verify strict ordering in the consumer.
    generated.sort(key=lambda bar: (bar.timestamp.minute % 7, bar.token_address), reverse=True)
    return generated
