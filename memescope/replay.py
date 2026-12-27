from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

from memescope.models import FieldValue, HistoricalBar, TokenSnapshot, ensure_utc, parse_iso, to_iso


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def build_provider_replay_bars(
    *,
    chain: str,
    discoveries: list[TokenSnapshot],
    candles: list[dict[str, Any]],
    replay_as_of: datetime,
) -> tuple[list[HistoricalBar], list[str]]:
    """Build provider-data replay bars without inventing discovery or executable prices.

    Rules:
      * A candle's decision time is its bucket-close time (candle_at + interval).
      * The OHLCV response must have been stored locally by ``replay_as_of`` and the
        bucket must have closed by then. OHLCV is archived market data; it never
        creates a discovery record or a first_seen_at.
      * A bar exists only if a locally stored discovery snapshot for the same chain,
        pool, token, provider and synthetic label was observed at or before the
        decision time. Future discovery snapshots are never used.
      * Discovery field timestamps are preserved exactly. Only a synthetic close
        mark is overlaid at the bucket-close time; it is labelled as an OHLCV mark,
        not a guaranteed executable price.
      * Bars are filled by the backtester at the next bar's open / intrabar levels,
        which is an explicit assumption, never a guarantee.
    """

    replay_as_of = ensure_utc(replay_as_of)
    errors: list[str] = []
    by_pool: dict[tuple[str, str], list[TokenSnapshot]] = {}
    for snapshot in discoveries:
        by_pool.setdefault((snapshot.chain, snapshot.pair_address), []).append(snapshot)
    for values in by_pool.values():
        values.sort(key=lambda snap: (ensure_utc(snap.observed_at), ensure_utc(snap.fetched_at)))

    bars: list[HistoricalBar] = []
    seen: set[tuple[str, str, datetime]] = set()
    no_discovery_reported: set[str] = set()

    for index, candle in enumerate(candles):
        try:
            candle_chain = str(candle["chain"])
            pool_address = str(candle["pool_address"])
            token_address = str(candle["token_address"])
            provider = str(candle["provider"])
            synthetic = bool(candle["synthetic"])
            candle_at = ensure_utc(parse_iso(str(candle["candle_at"])))
            observed_at = ensure_utc(parse_iso(str(candle["observed_at"])))
            interval_seconds = int(candle["interval_seconds"])
            open_p = _finite(candle["open"])
            high_p = _finite(candle["high"])
            low_p = _finite(candle["low"])
            close_p = _finite(candle["close"])
            volume = _finite(candle["volume"])
        except (KeyError, TypeError, ValueError):
            errors.append(f"REPLAY_CANDLE_INVALID_SKIPPED:{index}")
            continue
        if candle_chain != chain:
            errors.append(f"REPLAY_CHAIN_MISMATCH_SKIPPED:{pool_address}")
            continue
        if interval_seconds <= 0 or candle_at > observed_at:
            errors.append(f"REPLAY_CANDLE_TIME_INVALID_SKIPPED:{pool_address}")
            continue
        if (
            open_p is None or high_p is None or low_p is None or close_p is None
            or volume is None or min(open_p, high_p, low_p, close_p) <= 0 or volume < 0
            or high_p < max(open_p, close_p) or low_p > min(open_p, close_p) or low_p > high_p
        ):
            errors.append(f"REPLAY_CANDLE_OHLC_INVALID_SKIPPED:{pool_address}")
            continue
        decision_time = candle_at + timedelta(seconds=interval_seconds)
        if observed_at > replay_as_of:
            errors.append(f"REPLAY_CANDLE_OBSERVED_AFTER_REPLAY_AS_OF:{pool_address}")
            continue
        if decision_time > replay_as_of:
            errors.append(f"REPLAY_CANDLE_FUTURE_BUCKET_SKIPPED:{pool_address}")
            continue

        candidates = by_pool.get((chain, pool_address), [])
        if not candidates:
            if pool_address not in no_discovery_reported:
                errors.append(f"REPLAY_NO_LOCAL_DISCOVERY_RECORD:{pool_address}")
                no_discovery_reported.add(pool_address)
            continue
        matching = [
            snap for snap in candidates
            if snap.token_address == token_address
            and snap.source == provider
            and bool(snap.synthetic) == synthetic
            and ensure_utc(snap.observed_at) <= decision_time
            and ensure_utc(snap.fetched_at) <= decision_time
        ]
        if not matching:
            pool_candidates = by_pool.get((chain, pool_address), [])
            if any(
                snap.token_address != token_address
                or snap.source != provider
                or bool(snap.synthetic) != synthetic
                for snap in pool_candidates
            ):
                errors.append(f"REPLAY_TOKEN_OR_SOURCE_MISMATCH_SKIPPED:{pool_address}")
            else:
                errors.append(f"REPLAY_NO_DISCOVERY_AT_OR_BEFORE_DECISION:{pool_address}")
            continue
        discovery = matching[-1]
        if bool(discovery.synthetic) != synthetic or discovery.source != provider:
            errors.append(f"REPLAY_DISCOVERY_SOURCE_MISMATCH_SKIPPED:{pool_address}")
            continue
        if (chain, pool_address, decision_time) in seen:
            errors.append(f"REPLAY_DUPLICATE_BAR_SKIPPED:{pool_address}")
            continue
        seen.add((chain, pool_address, decision_time))

        snapshot = discovery.model_copy(deep=True)
        discovery_fetched_at = ensure_utc(snapshot.fetched_at)
        # The derived decision-time view is assembled when the bucket closes; its
        # fetched_at records that assembly time while discovery observed_at and
        # non-price field timestamps stay untouched.
        snapshot.fetched_at = decision_time
        price_field = snapshot.fields.get("price_usd")
        note = (
            "OHLCV bucket-close mark overlaid for replay at bucket completion; "
            "not a guaranteed executable price and not proof of past discovery"
        )
        if price_field is not None:
            price_field = price_field.model_copy(deep=True)
            price_field.value = close_p
            price_field.observed_at = decision_time
            price_field.verified = True
            price_field.note = note
            price_field.source_timestamp = decision_time
            price_field.endpoint = candle.get("endpoint") if isinstance(candle.get("endpoint"), str) else None
            price_field.raw_hash = candle.get("raw_hash") if isinstance(candle.get("raw_hash"), str) else None
        else:
            price_field = FieldValue(
                value=close_p,
                observed_at=decision_time,
                source=provider,
                synthetic=synthetic,
                verified=True,
                chain=chain,
                token_address=token_address,
                pair_address=pool_address,
                endpoint=candle.get("endpoint") if isinstance(candle.get("endpoint"), str) else None,
                raw_hash=candle.get("raw_hash") if isinstance(candle.get("raw_hash"), str) else None,
                source_timestamp=decision_time,
                note=note,
            )
        snapshot.fields["price_usd"] = price_field
        raw = dict(snapshot.raw) if isinstance(snapshot.raw, dict) else {}
        raw["replay"] = {
            "discovery_observed_at": to_iso(discovery.observed_at),
            "discovery_snapshot_observed_at": to_iso(discovery.observed_at),
            "discovery_fetched_at": to_iso(discovery_fetched_at),
            "derived_snapshot_fetched_at": to_iso(decision_time),
            "candle_at": to_iso(candle_at),
            "candle_complete_at": to_iso(decision_time),
            "ohlcv_observed_at": to_iso(observed_at),
            "replay_as_of": to_iso(replay_as_of),
            "price_is_execution_guarantee": False,
            "ohlcv_is_discovery_evidence": False,
            "note": "OHLCV close mark is not guaranteed executable; local discovery record is required.",
        }
        snapshot.raw = raw
        # Discovery observed_at and non-price field times stay untouched; only the
        # price mark and derived snapshot assembly time are new.
        bars.append(
            HistoricalBar(
                timestamp=decision_time,
                chain=chain,
                token_address=token_address,
                pair_address=pool_address,
                symbol=snapshot.symbol,
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                snapshot=snapshot,
                source=provider,
                synthetic=synthetic,
            )
        )
    bars.sort(key=lambda bar: (bar.timestamp, bar.pair_address))
    return bars, errors
