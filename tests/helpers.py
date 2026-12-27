from __future__ import annotations

import copy
from datetime import datetime, timezone

import yaml

FIXED_NOW = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)


def by_symbol(snapshots, symbol: str):
    return next(item for item in snapshots if item.symbol == symbol)


def clone(snapshot):
    return snapshot.model_copy(deep=True)


def at(snapshot, now: datetime, *, price=None, liquidity=None):
    item = clone(snapshot)
    item.observed_at = now
    item.fetched_at = now
    for field in item.fields.values():
        field.observed_at = now
    if price is not None:
        item.fields["price_usd"].value = price
    if liquidity is not None:
        item.fields["liquidity_usd"].value = liquidity
    return item


def raw_config() -> dict:
    with open("config/demo.yaml", "r", encoding="utf-8") as handle:
        return copy.deepcopy(yaml.safe_load(handle))
