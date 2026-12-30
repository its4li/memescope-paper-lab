from __future__ import annotations

import copy
import hashlib
import math
from datetime import datetime, timedelta
from typing import Any

from memescope.config import Config
from memescope.db import json_dumps
from memescope.metrics import compute_metrics
from memescope.models import ensure_utc, parse_iso, to_iso

MIN_EVIDENCE_CLOSED_TRADES = 30
MIN_TEST_SEGMENT_TRADES = 10
SEGMENT_FRACTIONS = {"train": 0.6, "validation": 0.2, "test": 0.2}


def config_rules_hash(config: Config) -> str:
    """Stable hash of frozen strategy/accounting rules; notes and file paths excluded."""

    payload = {
        "scoring": config.scoring.model_dump(),
        "paper": config.paper.model_dump(exclude={"notes"}),
        "max_open_positions": config.paper.max_open_positions,
        "min_score": config.paper.min_score,
        "stop_loss_pct": config.paper.stop_loss_pct,
    }
    return hashlib.sha256(json_dumps(payload).encode("utf-8")).hexdigest()


def split_window(window_start: datetime, window_end: datetime) -> list[dict[str, Any]]:
    start = ensure_utc(window_start)
    end = ensure_utc(window_end)
    total = max(0.0, (end - start).total_seconds())
    train_end = start + timedelta(seconds=total * SEGMENT_FRACTIONS["train"])
    validation_end = train_end + timedelta(seconds=total * SEGMENT_FRACTIONS["validation"])
    return [
        {"name": "train", "start": start, "end": train_end},
        {"name": "validation", "start": train_end, "end": validation_end},
        {"name": "test", "start": validation_end, "end": end},
    ]


def _segment_for(timestamp: datetime, segments: list[dict[str, Any]]) -> str | None:
    value = ensure_utc(timestamp)
    for index, segment in enumerate(segments):
        is_last = index == len(segments) - 1
        if segment["start"] <= value < segment["end"] or (is_last and value == segment["end"]):
            return segment["name"]
    return None


def compute_exposure_seconds(
    closed_trades: list[dict[str, Any]],
    open_trade: dict[str, Any] | None,
    window_end: datetime,
) -> dict[str, Any]:
    """Total time in market across closed and currently open paper trades."""

    total = 0.0
    details: list[dict[str, Any]] = []
    for trade in closed_trades:
        try:
            opened = parse_iso(str(trade.get("opened_at")))
            closed = parse_iso(str(trade.get("closed_at")))
        except ValueError:
            continue
        if opened is None or closed is None:
            continue
        seconds = max(0.0, (ensure_utc(closed) - ensure_utc(opened)).total_seconds())
        total += seconds
        details.append({"trade_id": trade.get("id"), "seconds": seconds, "status": "CLOSED"})
    if open_trade is not None:
        try:
            opened = parse_iso(str(open_trade.get("opened_at")))
        except ValueError:
            opened = None
        if opened is not None:
            seconds = max(0.0, (ensure_utc(window_end) - ensure_utc(opened)).total_seconds())
            total += seconds
            details.append({"trade_id": open_trade.get("id"), "seconds": seconds, "status": "OPEN_MARKED_TO_WINDOW_END"})
    return {"exposure_seconds": round(total, 3), "trades": details}


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _baseline_cost_assumption(config: Config) -> dict[str, Any]:
    return {
        "model": "CONFIGURED_DEMO_BASELINE_COST_ASSUMPTION",
        "calibrated_against_fills": False,
        "cost_scope": "PARTIAL_ESTIMATE_NOT_ALL_IN",
        "round_trip_fee_bps": 2 * float(config.paper.taker_fee_bps),
        "round_trip_slippage_bps": 2 * float(config.paper.slippage_bps),
        "round_trip_cost_fraction": (
            2 * float(config.paper.taker_fee_bps) + 2 * float(config.paper.slippage_bps)
        ) / 10000.0,
        "baseline_note": (
            "Simplified fixed-bps round-trip reduction on retrospective close marks; pool depth, "
            "quote-specific fee/slippage, and intraperiod path are not modeled."
        ),
        "network_fee_usd": None,
        "network_fee_treatment": "UNKNOWN_NOT_INCLUDED_NO_SOL_USD_CONVERSION_OR_SETTLEMENT",
        "real_fill_reconciliation": "UNAVAILABLE_NO_EXECUTED_FILLS_IN_PAPER_MODE",
        "strategy_note": (
            "Strategy per-pool returns use closed paper trades' realized_pnl_usd (already net of "
            "simulated fees and slippage) divided by sum(entry_notional_usd) inside the pool's eligible window."
        ),
        "configured_taker_fee_bps": float(config.paper.taker_fee_bps),
        "configured_slippage_bps": float(config.paper.slippage_bps),
    }


def baseline_report(
    discoveries: list[dict[str, Any]],
    candles: list[dict[str, Any]],
    config: Config,
    eval_as_of: datetime,
    *,
    window_start: datetime | None = None,
    closed_trades: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aligned strategy/baseline comparison over each pool's eligible window.

    For every pool, the eligible start is ``max(configured evaluation start,
    first_seen_at)``. No candle or strategy trade before that timestamp is used on
    either side. Baseline and strategy are both aggregated equal-weight across the
    same aligned cohort over the common evaluation end; missing/invalid discovery
    availability or baseline data is reported explicitly and prevents an
    excess-return classification.

    Baseline marks are retrospective close marks, not point-in-time evidence.
    """

    as_of = ensure_utc(eval_as_of)
    period_start = ensure_utc(window_start) if window_start is not None else None
    trades_supplied = closed_trades is not None
    by_pool: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for candle in candles:
        key = (str(candle.get("chain")), str(candle.get("pool_address")))
        by_pool.setdefault(key, []).append(candle)

    cost_assumption = _baseline_cost_assumption(config)
    cost_fraction = float(cost_assumption["round_trip_cost_fraction"])
    per_pool: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    discovery_by_id: dict[str, dict[str, Any]] = {}
    for discovery in discoveries:
        chain = str(discovery.get("chain"))
        pool = str(discovery.get("pool_address"))
        pool_id = f"{chain}:{pool}"
        discovery_by_id.setdefault(pool_id, discovery)
    eligible_pool_ids = sorted(discovery_by_id)
    if period_start is None:
        skipped = [
            {"pool_id": pool_id, "pool_address": pool_id.split(":", 1)[1], "reason": "MISSING_EVALUATION_WINDOW_START"}
            for pool_id in eligible_pool_ids
        ]
    elif period_start > as_of:
        skipped = [
            {"pool_id": pool_id, "pool_address": pool_id.split(":", 1)[1], "reason": "EVALUATION_WINDOW_START_AFTER_END"}
            for pool_id in eligible_pool_ids
        ]

    normalized_trades: list[dict[str, Any]] = []
    trade_data_issues: list[dict[str, Any]] = []
    if trades_supplied:
        for trade in closed_trades or []:
            if not isinstance(trade, dict):
                trade_data_issues.append({"trade_id": None, "reason": "TRADE_NOT_OBJECT"})
                continue
            trade_id = trade.get("id")
            chain_raw = trade.get("chain")
            pool_raw = trade.get("pair_address")
            if (
                not isinstance(chain_raw, str)
                or not chain_raw.strip()
                or not isinstance(pool_raw, str)
                or not pool_raw.strip()
            ):
                trade_data_issues.append({"trade_id": trade_id, "reason": "TRADE_POOL_IDENTITY_MISSING"})
                continue
            try:
                opened = parse_iso(str(trade.get("opened_at")))
                closed = parse_iso(str(trade.get("closed_at")))
            except ValueError:
                opened = None
                closed = None
            if opened is None or closed is None:
                trade_data_issues.append({"trade_id": trade_id, "reason": "TRADE_TIMESTAMPS_MISSING_OR_INVALID"})
                continue
            opened = ensure_utc(opened)
            closed = ensure_utc(closed)
            if closed < opened:
                trade_data_issues.append({"trade_id": trade_id, "reason": "TRADE_CLOSED_BEFORE_OPENED"})
                continue
            realized = _finite_number(trade.get("realized_pnl_usd"))
            notional = _positive(trade.get("entry_notional_usd"))
            if realized is None:
                trade_data_issues.append({"trade_id": trade_id, "reason": "TRADE_REALIZED_PNL_MISSING_OR_INVALID"})
                continue
            if notional is None:
                trade_data_issues.append({"trade_id": trade_id, "reason": "TRADE_ENTRY_NOTIONAL_MISSING_OR_INVALID"})
                continue
            normalized_trades.append(
                {
                    "trade_id": trade_id,
                    "pool_id": f"{chain_raw.strip()}:{pool_raw.strip()}",
                    "opened_at": opened,
                    "closed_at": closed,
                    "realized_pnl_usd": realized,
                    "entry_notional_usd": notional,
                }
            )

    eligible_windows: dict[str, tuple[datetime, datetime]] = {}
    if period_start is not None and period_start <= as_of:
        for pool_id in eligible_pool_ids:
            discovery = discovery_by_id[pool_id]
            chain, pool = pool_id.split(":", 1)
            symbol = discovery.get("symbol")
            synthetic = bool(discovery.get("synthetic"))
            provider = discovery.get("first_provider")
            try:
                first_seen = parse_iso(str(discovery.get("first_seen_at")))
            except ValueError:
                first_seen = None
            if first_seen is None:
                skipped.append(
                    {
                        "pool_id": pool_id,
                        "pool_address": pool,
                        "reason": "MISSING_OR_INVALID_FIRST_SEEN_AT",
                    }
                )
                continue
            first_seen = ensure_utc(first_seen)
            eligible_start = max(period_start, first_seen)
            if eligible_start > as_of:
                skipped.append(
                    {
                        "pool_id": pool_id,
                        "pool_address": pool,
                        "first_seen_at": to_iso(first_seen),
                        "reason": "FIRST_SEEN_AFTER_EVALUATION_END",
                    }
                )
                continue
            eligible_windows[pool_id] = (eligible_start, as_of)
            valid_by_candle: dict[datetime, dict[str, Any]] = {}
            pre_eligible_candles = 0
            for candle in by_pool.get((chain, pool), []):
                if bool(candle.get("synthetic")) != synthetic:
                    continue
                if provider is not None and candle.get("provider") not in {provider, discovery.get("last_provider")}:
                    continue
                try:
                    candle_at = ensure_utc(parse_iso(str(candle.get("candle_at"))))
                    observed_raw = candle.get("observed_at")
                    if observed_raw is None or (isinstance(observed_raw, str) and not observed_raw.strip()):
                        continue
                    observed_at = ensure_utc(parse_iso(str(observed_raw)))
                except ValueError:
                    continue
                if candle_at < eligible_start or observed_at < eligible_start:
                    pre_eligible_candles += 1
                    continue
                interval = int(candle.get("interval_seconds") or 0)
                if interval <= 0:
                    continue
                complete_at = candle_at + timedelta(seconds=interval)
                close = _positive(candle.get("close"))
                if close is None:
                    continue
                if observed_at > as_of or complete_at > as_of:
                    continue
                previous = valid_by_candle.get(candle_at)
                if previous is None or ensure_utc(parse_iso(str(previous["observed_at"]))) < observed_at:
                    valid_by_candle[candle_at] = {
                        **candle,
                        "_candle_at": candle_at,
                        "_complete_at": complete_at,
                        "_close": close,
                        "_observed_at": observed_at,
                    }
            series = [valid_by_candle[key] for key in sorted(valid_by_candle)]
            if len(series) < 2:
                skipped.append(
                    {
                        "pool_id": pool_id,
                        "pool_address": pool,
                        "first_seen_at": to_iso(first_seen),
                        "eligible_start": to_iso(eligible_start),
                        "eligible_end": to_iso(as_of),
                        "pre_eligible_candles_excluded": pre_eligible_candles,
                        "reason": "FEWER_THAN_TWO_ELIGIBLE_COMPLETE_CANDLES",
                    }
                )
                continue
            start_mark = series[0]
            end_mark = series[-1]
            first_close = start_mark["_close"]
            last_close = end_mark["_close"]
            gross = last_close / first_close - 1.0
            net = (1.0 + gross) * (1.0 - cost_fraction) - 1.0
            per_pool.append(
                {
                    "pool_id": pool_id,
                    "chain": chain,
                    "pool_address": pool,
                    "symbol": symbol,
                    "synthetic": synthetic,
                    "provider": provider,
                    "first_seen_at": to_iso(first_seen),
                    "eligible_start": to_iso(eligible_start),
                    "eligible_end": to_iso(as_of),
                    "eligible_start_policy": "max(configured_evaluation_start, first_seen_at)",
                    "pre_eligible_candles_excluded": pre_eligible_candles,
                    "candle_count": len(series),
                    "first_candle_at": to_iso(start_mark["_complete_at"]),
                    "last_candle_at": to_iso(end_mark["_complete_at"]),
                    "opening_candle_at": to_iso(start_mark["_candle_at"]),
                    "closing_candle_at": to_iso(end_mark["_candle_at"]),
                    "opening_mark_completed_at": to_iso(start_mark["_complete_at"]),
                    "closing_mark_completed_at": to_iso(end_mark["_complete_at"]),
                    "opening_mark_observed_at": to_iso(start_mark["_observed_at"]),
                    "closing_mark_observed_at": to_iso(end_mark["_observed_at"]),
                    "opening_before_first_seen": False,
                    "first_close_mark": first_close,
                    "last_close_mark": last_close,
                    "gross_return_pct": round(gross * 100.0, 6),
                    "net_return_pct": round(net * 100.0, 6),
                    "execution_quality": "close_mark_not_executable",
                    "strategy_window_start": to_iso(eligible_start),
                    "strategy_window_end": to_iso(as_of),
                }
            )

    trades_by_pool: dict[str, list[dict[str, Any]]] = {}
    trades_outside_cohort: list[dict[str, Any]] = []
    trades_outside_window: list[dict[str, Any]] = []
    for trade in normalized_trades:
        window = eligible_windows.get(trade["pool_id"])
        if window is None:
            trades_outside_cohort.append(
                {
                    "trade_id": trade["trade_id"],
                    "pool_id": trade["pool_id"],
                    "reason": "POOL_NOT_IN_ELIGIBLE_COHORT",
                }
            )
            continue
        eligible_start, eligible_end = window
        if trade["opened_at"] < eligible_start or trade["closed_at"] > eligible_end:
            trades_outside_window.append(
                {
                    "trade_id": trade["trade_id"],
                    "pool_id": trade["pool_id"],
                    "opened_at": to_iso(trade["opened_at"]),
                    "closed_at": to_iso(trade["closed_at"]),
                    "eligible_start": to_iso(eligible_start),
                    "eligible_end": to_iso(eligible_end),
                    "reason": "TRADE_OUTSIDE_POOL_ELIGIBLE_WINDOW",
                }
            )
            continue
        trades_by_pool.setdefault(trade["pool_id"], []).append(trade)

    strategy_unavailable_pool_ids: list[str] = []
    for pool in per_pool:
        pool_id = pool["pool_id"]
        pool_trades = trades_by_pool.get(pool_id, [])
        if not trades_supplied:
            pool.update(
                {
                    "strategy_closed_trade_count": 0,
                    "strategy_deployed_notional_usd": 0.0,
                    "strategy_net_pnl_usd": 0.0,
                    "strategy_net_return_pct": None,
                    "strategy_return_basis": "STRATEGY_TRADE_DATA_NOT_PROVIDED",
                }
            )
            continue
        if not pool_trades:
            pool.update(
                {
                    "strategy_closed_trade_count": 0,
                    "strategy_deployed_notional_usd": 0.0,
                    "strategy_net_pnl_usd": 0.0,
                    "strategy_net_return_pct": 0.0,
                    "strategy_return_basis": "untraded_pool_equal_weight_zero_return",
                }
            )
            continue
        total_pnl = sum(item["realized_pnl_usd"] for item in pool_trades)
        total_notional = sum(item["entry_notional_usd"] for item in pool_trades)
        if total_notional <= 0:
            strategy_unavailable_pool_ids.append(pool_id)
            pool.update(
                {
                    "strategy_closed_trade_count": len(pool_trades),
                    "strategy_deployed_notional_usd": round(total_notional, 8),
                    "strategy_net_pnl_usd": round(total_pnl, 8),
                    "strategy_net_return_pct": None,
                    "strategy_return_basis": "UNAVAILABLE_NON_POSITIVE_ENTRY_NOTIONAL",
                }
            )
            continue
        strategy_return = total_pnl / total_notional * 100.0
        pool.update(
            {
                "strategy_closed_trade_count": len(pool_trades),
                "strategy_deployed_notional_usd": round(total_notional, 8),
                "strategy_net_pnl_usd": round(total_pnl, 8),
                "strategy_net_return_pct": round(strategy_return, 6),
                "strategy_return_basis": (
                    "sum(realized_pnl_usd)/sum(entry_notional_usd) for closed paper trades "
                    "inside [eligible_start, eligible_end]"
                ),
            }
        )
    for pool_id, items in trades_by_pool.items():
        if not any(pool["pool_id"] == pool_id for pool in per_pool):
            for item in items:
                trades_outside_cohort.append(
                    {
                        "trade_id": item["trade_id"],
                        "pool_id": pool_id,
                        "reason": "POOL_BASELINE_DATA_UNAVAILABLE",
                    }
                )

    included_pool_ids = sorted(pool["pool_id"] for pool in per_pool)
    excluded_pool_ids = sorted(set(eligible_pool_ids) - set(included_pool_ids))
    aligned_cohort_pool_ids = sorted(
        pool["pool_id"]
        for pool in per_pool
        if trades_supplied and pool.get("strategy_net_return_pct") is not None
    )
    aligned_cohort_pool_ids = [
        pool_id for pool_id in aligned_cohort_pool_ids if pool_id in included_pool_ids
    ]
    period = {
        "start": to_iso(period_start) if period_start is not None else None,
        "end": to_iso(as_of),
    }
    pool_eligible_windows = {
        pool_id: {
            "start": to_iso(start),
            "end": to_iso(end),
            "basis": "max(configured_evaluation_start, first_seen_at)",
        }
        for pool_id, (start, end) in sorted(eligible_windows.items())
    }
    alignment_reasons: list[str] = []
    if not trades_supplied:
        alignment_reasons.append("STRATEGY_TRADE_DATA_NOT_PROVIDED")
    if trade_data_issues:
        alignment_reasons.append("STRATEGY_TRADE_DATA_UNALIGNABLE")
    if trades_outside_cohort:
        alignment_reasons.append("STRATEGY_TRADES_OUTSIDE_ELIGIBLE_COHORT")
    if strategy_unavailable_pool_ids:
        alignment_reasons.append("STRATEGY_RETURNS_UNAVAILABLE_FOR_POOLS")
    if excluded_pool_ids:
        alignment_reasons.append("INCOMPLETE_ELIGIBLE_POOL_COHORT")

    reasons: list[str] = []
    if not eligible_pool_ids:
        reasons.append("NO_DISCOVERED_POOLS")
    if period_start is None:
        reasons.append("MISSING_EVALUATION_WINDOW_START")
    elif period_start > as_of:
        reasons.append("EVALUATION_WINDOW_START_AFTER_END")
    if excluded_pool_ids:
        reasons.append("MISSING_OR_INCOMPLETE_BASELINE_DATA_FOR_POOLS")
    reasons.extend(alignment_reasons)
    available = bool(per_pool)
    pool_set_matches = bool(eligible_pool_ids) and included_pool_ids == eligible_pool_ids and not skipped
    aligned = bool(
        available
        and period_start is not None
        and period_start <= as_of
        and pool_set_matches
        and not alignment_reasons
        and aligned_cohort_pool_ids == eligible_pool_ids
    )
    if not available and not reasons:
        reasons.append("NO_VALID_COMPLETE_OHLCV_FOR_DISCOVERED_POOLS")
    reasons = sorted(set(reasons))
    baseline_equal_net = None
    if available:
        baseline_equal_net = round(
            sum(p["net_return_pct"] for p in per_pool) / len(per_pool), 6
        )
    strategy_equal_net = None
    if per_pool and len(aligned_cohort_pool_ids) == len(per_pool):
        strategy_equal_net = round(
            sum(float(p["strategy_net_return_pct"]) for p in per_pool) / len(per_pool), 6
        )
    comparison = {
        "comparable": aligned,
        "status": (
            "COMPARABLE" if aligned else
            "NOT_COMPARABLE" if available or eligible_pool_ids else
            "INSUFFICIENT_DATA"
        ),
        "reasons": reasons,
        "period": period,
        "eligible_pool_ids": eligible_pool_ids,
        "eligible_pool_count": len(eligible_pool_ids),
        "included_pool_ids": included_pool_ids,
        "excluded_pool_ids": excluded_pool_ids,
        "aligned_cohort_pool_ids": aligned_cohort_pool_ids,
        "aligned_cohort_pool_count": len(aligned_cohort_pool_ids),
        "pool_set_matches": bool(pool_set_matches),
        "pool_eligible_windows": pool_eligible_windows,
        "eligible_start_policy": "max(configured_evaluation_start, first_seen_at)",
        "excluded_pools": skipped,
        "strategy_trade_exclusions": {
            "invalid_or_unassignable_trades": trade_data_issues,
            "trades_outside_cohort": trades_outside_cohort,
            "trades_outside_eligible_window": trades_outside_window,
        },
        "strategy_unavailable_pool_ids": strategy_unavailable_pool_ids,
        "strategy_baseline_aligned": aligned,
        "baseline_equal_weight_net_return_pct": baseline_equal_net,
        "strategy_equal_weight_net_return_pct": strategy_equal_net,
        "aggregation": {
            "method": "equal_weight_across_aligned_cohort",
            "weighting": "each eligible pool has equal weight; untraded pools count as 0% strategy return",
            "strategy_return_basis": (
                "sum(realized_pnl_usd)/sum(entry_notional_usd) per pool over closed paper trades "
                "inside [max(evaluation_start, first_seen_at), evaluation_end]"
            ),
            "baseline_return_basis": (
                "close-to-close mark return from first complete eligible candle starting at/after "
                "eligible_start to last complete candle at/before evaluation_end"
            ),
        },
        "method": "equal_weight_buy_and_hold_close_mark",
        "mark_policy": "first_to_last_complete_eligible_candle_close_within_eligible_window",
        "cost_assumption": cost_assumption,
        "retrospective_close_mark": True,
        "point_in_time_evidence": False,
        "note": (
            "Comparable only when every locally discovered pool has trustworthy availability time, "
            "complete baseline marks, and aligned strategy returns over each pool's exact eligible "
            "window [max(configured_start, first_seen_at), common_end]."
        ),
    }
    base_fields: dict[str, Any] = {
        "method": "equal_weight_buy_and_hold_close_mark",
        "execution_quality": "close_mark_not_executable",
        "comparable": aligned,
        "comparison_status": comparison["status"],
        "cost_assumption": cost_assumption,
        "period": period,
        "eligible_pool_ids": eligible_pool_ids,
        "eligible_pool_count": len(eligible_pool_ids),
        "included_pool_ids": included_pool_ids,
        "excluded_pool_ids": excluded_pool_ids,
        "aligned_cohort_pool_ids": aligned_cohort_pool_ids,
        "aligned_cohort_pool_count": len(aligned_cohort_pool_ids),
        "pool_eligible_windows": pool_eligible_windows,
        "eligibility_policy": "max(configured_evaluation_start, first_seen_at)",
        "pool_ids": included_pool_ids,
        "pool_count": len(per_pool),
        "pools": per_pool,
        "skipped_pools": skipped,
        "comparison": comparison,
        "retrospective_close_mark": True,
        "point_in_time_evidence": False,
        "not_executable_warning": (
            "OHLCV closes are marks, not guaranteed executable prices; baseline ignores "
            "pool depth and path and is retrospective, not point-in-time evidence."
        ),
    }
    if not available:
        return {
            **base_fields,
            "available": False,
            "reason": reasons[0] if reasons else "NO_VALID_COMPLETE_OHLCV_FOR_DISCOVERED_POOLS",
            "synthetic": None,
            "mixed_sources": False,
            "equal_weight_gross_return_pct": None,
            "equal_weight_net_return_pct": None,
            "strategy_equal_weight_net_return_pct": None,
        }
    equal_weight_gross = sum(p["gross_return_pct"] for p in per_pool) / len(per_pool)
    synthetic_flags = {bool(p["synthetic"]) for p in per_pool}
    return {
        **base_fields,
        "available": True,
        "reason": None,
        "equal_weight_gross_return_pct": round(equal_weight_gross, 6),
        "equal_weight_net_return_pct": baseline_equal_net,
        "strategy_equal_weight_net_return_pct": strategy_equal_net,
        "synthetic": all(synthetic_flags) if len(synthetic_flags) == 1 else None,
        "mixed_sources": len(synthetic_flags) > 1,
    }


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and number == number and number != float("inf") else None


def build_segments(
    closed_trades: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    starting_balance_usd: float,
) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {segment["name"]: [] for segment in segments}
    unassigned = 0
    for trade in closed_trades:
        try:
            opened = parse_iso(str(trade.get("opened_at")))
        except ValueError:
            opened = None
        name = _segment_for(opened, segments) if opened is not None else None
        if name is None:
            unassigned += 1
        else:
            buckets[name].append(trade)
    results: list[dict[str, Any]] = []
    for segment in segments:
        trades = buckets[segment["name"]]
        metrics = compute_metrics(trades, starting_balance_usd=starting_balance_usd, label=f"SEGMENT_{segment['name'].upper()}")
        results.append(
            {
                "name": segment["name"],
                "start": to_iso(segment["start"]),
                "end": to_iso(segment["end"]),
                "assignment_basis": "trade.opened_at",
                "closed_trade_count": metrics["closed_trade_count"],
                "win_rate": metrics["win_rate"],
                "net_pnl_after_assumed_costs_usd": metrics["net_pnl_after_assumed_costs_usd"],
                "average_win_usd": metrics["average_win_usd"],
                "average_loss_usd": metrics["average_loss_usd"],
                "expectancy_per_closed_trade_usd": metrics["expectancy_per_closed_trade_usd"],
                "profit_factor": metrics["profit_factor"],
                "profit_factor_note": metrics["profit_factor_note"],
                "sample_warning": metrics["sample_warning"],
            }
        )
    return results + [{"name": "unassigned", "closed_trade_count": unassigned, "note": "Trades with unparsable opened_at"}] if unassigned else results


def _baseline_comparable(baseline: dict[str, Any]) -> bool:
    """True only when strategy and baseline cohorts and eligible windows align."""

    if not isinstance(baseline, dict) or not baseline.get("available"):
        return False
    comparison = baseline.get("comparison")
    if not isinstance(comparison, dict):
        return False
    eligible = comparison.get("eligible_pool_ids")
    included = comparison.get("included_pool_ids")
    aligned = comparison.get("aligned_cohort_pool_ids")
    return bool(
        comparison.get("comparable") is True
        and comparison.get("period_matches_report_window", True) is True
        and comparison.get("eligible_windows_match_report_window", True) is True
        and comparison.get("pool_set_matches") is True
        and comparison.get("strategy_baseline_aligned") is True
        and isinstance(eligible, list)
        and bool(eligible)
        and eligible == included
        and eligible == aligned
        and comparison.get("strategy_equal_weight_net_return_pct") is not None
        and comparison.get("baseline_equal_weight_net_return_pct") is not None
        and not comparison.get("excluded_pool_ids")
        and not comparison.get("excluded_pools")
    )


def _normalize_baseline_comparison(
    baseline: dict[str, Any],
    discoveries: list[dict[str, Any]],
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    """Re-check computed/overridden baseline against this report's window and cohort."""

    if not isinstance(baseline, dict):
        return baseline
    normalized = copy.deepcopy(baseline)
    comparison = (
        dict(normalized.get("comparison"))
        if isinstance(normalized.get("comparison"), dict)
        else {}
    )
    reasons = [str(item) for item in (comparison.get("reasons") or [])]
    discovery_by_id: dict[str, dict[str, Any]] = {}
    for discovery in discoveries:
        if not isinstance(discovery, dict):
            continue
        if discovery.get("chain") is None or discovery.get("pool_address") is None:
            continue
        pool_id = f"{discovery.get('chain')}:{discovery.get('pool_address')}"
        discovery_by_id.setdefault(pool_id, discovery)
    expected_ids = sorted(discovery_by_id)
    expected_windows: dict[str, dict[str, str]] = {}
    expected_windows_complete = bool(expected_ids)
    for pool_id in expected_ids:
        try:
            first_seen = parse_iso(str(discovery_by_id[pool_id].get("first_seen_at")))
        except ValueError:
            first_seen = None
        if first_seen is None:
            expected_windows_complete = False
            continue
        eligible_start = max(ensure_utc(window_start), ensure_utc(first_seen))
        eligible_end = ensure_utc(window_end)
        if eligible_start > eligible_end:
            expected_windows_complete = False
            continue
        expected_windows[pool_id] = {
            "start": to_iso(eligible_start),
            "end": to_iso(eligible_end),
        }
    period = comparison.get("period") or normalized.get("period") or {}
    period_start = parse_iso(period.get("start")) if isinstance(period, dict) else None
    period_end = parse_iso(period.get("end")) if isinstance(period, dict) else None
    period_matches = bool(
        period_start is not None
        and period_end is not None
        and ensure_utc(period_start) == ensure_utc(window_start)
        and ensure_utc(period_end) == ensure_utc(window_end)
    )
    if not period_matches:
        reasons.append("BASELINE_PERIOD_DOES_NOT_MATCH_EVALUATION_WINDOW")
    eligible = comparison.get("eligible_pool_ids")
    included = comparison.get("included_pool_ids")
    excluded_ids = comparison.get("excluded_pool_ids") or []
    excluded_pools = comparison.get("excluded_pools") or []
    pool_set_matches = bool(
        expected_ids
        and eligible == expected_ids
        and included == expected_ids
        and comparison.get("pool_set_matches") is True
        and not excluded_ids
        and not excluded_pools
    )
    if not pool_set_matches:
        reasons.append("BASELINE_POOL_SET_DOES_NOT_MATCH_STRATEGY_POOLS")
    baseline_windows = comparison.get("pool_eligible_windows")
    windows_match = bool(
        expected_windows_complete
        and isinstance(baseline_windows, dict)
        and set(baseline_windows) == set(expected_ids)
    )
    if windows_match:
        for pool_id in expected_ids:
            entry = baseline_windows.get(pool_id)
            if not isinstance(entry, dict):
                windows_match = False
                break
            try:
                entry_start = parse_iso(str(entry.get("start")))
                entry_end = parse_iso(str(entry.get("end")))
            except ValueError:
                entry_start = None
                entry_end = None
            expected = expected_windows[pool_id]
            if (
                entry_start is None
                or entry_end is None
                or to_iso(ensure_utc(entry_start)) != expected["start"]
                or to_iso(ensure_utc(entry_end)) != expected["end"]
            ):
                windows_match = False
                break
    if not windows_match:
        reasons.append("BASELINE_POOL_ELIGIBLE_WINDOWS_DO_NOT_MATCH")
    strategy_aligned = bool(
        comparison.get("strategy_baseline_aligned") is True
        and comparison.get("aligned_cohort_pool_ids") == expected_ids
        and comparison.get("strategy_equal_weight_net_return_pct") is not None
        and comparison.get("baseline_equal_weight_net_return_pct") is not None
    )
    if not strategy_aligned:
        reasons.append("BASELINE_STRATEGY_COHORTS_OR_WINDOWS_NOT_ALIGNED")
    comparable = bool(
        normalized.get("available")
        and comparison.get("comparable") is True
        and period_matches
        and pool_set_matches
        and windows_match
        and strategy_aligned
    )
    comparison["comparable"] = comparable
    comparison["strategy_baseline_aligned"] = comparable
    if comparable:
        comparison["status"] = "COMPARABLE"
    elif normalized.get("available") or comparison.get("eligible_pool_ids"):
        comparison["status"] = "NOT_COMPARABLE"
    else:
        comparison["status"] = "INSUFFICIENT_DATA"
    comparison["reasons"] = sorted(set(reasons))
    comparison["period_matches_report_window"] = period_matches
    comparison["pool_set_matches"] = pool_set_matches
    comparison["eligible_windows_match_report_window"] = windows_match
    comparison["expected_strategy_pool_ids"] = expected_ids
    comparison["expected_pool_eligible_windows"] = expected_windows
    if not isinstance(comparison.get("period"), dict):
        comparison["period"] = {
            "start": to_iso(window_start),
            "end": to_iso(window_end),
        }
    normalized["comparison"] = comparison
    normalized["comparable"] = comparable
    normalized["comparison_status"] = comparison["status"]
    return normalized


def viability_assessment(
    *,
    metrics: dict[str, Any],
    segments: list[dict[str, Any]],
    baseline: dict[str, Any],
    candidate_counts: dict[str, int],
    exposure_seconds: float,
) -> dict[str, Any]:
    closed = int(metrics.get("closed_trade_count") or 0)
    net_pnl = float(metrics.get("net_pnl_after_assumed_costs_usd") or 0.0)
    starting = float(metrics.get("starting_balance_usd") or 0.0)
    realized_return_pct = (net_pnl / starting * 100.0) if starting else None
    test = next((seg for seg in segments if seg.get("name") == "test"), None)
    comparison = baseline.get("comparison") if isinstance(baseline.get("comparison"), dict) else {}
    baseline_comparable = _baseline_comparable(baseline)
    baseline_return_pct = None
    strategy_aligned_return_pct = None
    if baseline_comparable:
        baseline_return_pct = _finite_number(comparison.get("baseline_equal_weight_net_return_pct"))
        strategy_aligned_return_pct = _finite_number(comparison.get("strategy_equal_weight_net_return_pct"))
    excess_return_pct_points = None
    if (
        baseline_comparable
        and strategy_aligned_return_pct is not None
        and baseline_return_pct is not None
    ):
        excess_return_pct_points = round(strategy_aligned_return_pct - baseline_return_pct, 6)
    caveats = [
        "Paper trading only; no real orders, fills, or execution guarantees.",
        "Results are descriptive and not proof of future returns.",
        "OHLCV close-mark baselines are not executable prices and are retrospective, not point-in-time evidence.",
        "Thresholds (score 65, 14% stop-loss) are unvalidated demo settings.",
        "Excess-return classification compares equal-weight per-pool strategy and baseline returns over each pool's eligible window [max(evaluation_start, first_seen_at), common_end] for the exact same cohort; portfolio realized return is descriptive.",
    ]
    thresholds = {
        "min_closed_trades": MIN_EVIDENCE_CLOSED_TRADES,
        "min_test_segment_trades": MIN_TEST_SEGMENT_TRADES,
        "chronological_split": SEGMENT_FRACTIONS,
    }
    reasons: list[str] = []
    if closed == 0:
        status = "not_enough_evidence_to_assess_profitability"
        reasons.append("NO_CLOSED_PAPER_TRADES")
        if candidate_counts.get("HOLD_INSUFFICIENT_DATA", 0) > 0:
            reasons.append("DISCOVERED_POOLS_HELD_ON_MISSING_OR_UNVERIFIED_CRITICAL_DATA")
    elif closed < MIN_EVIDENCE_CLOSED_TRADES:
        status = "not_enough_evidence_to_assess_profitability"
        reasons.append(f"CLOSED_TRADE_SAMPLE_BELOW_{MIN_EVIDENCE_CLOSED_TRADES}")
    elif net_pnl <= 0:
        status = "no_evidence_of_positive_performance_after_costs"
        reasons.append("NET_PNL_AFTER_MODELED_COSTS_NOT_POSITIVE")
    else:
        test_count = int((test or {}).get("closed_trade_count") or 0)
        test_net = float((test or {}).get("net_pnl_after_assumed_costs_usd") or 0.0)
        if test_count < MIN_TEST_SEGMENT_TRADES or test_net <= 0:
            status = "encouraging_sample_but_insufficient_out_of_sample_evidence"
            reasons.append("TEST_SEGMENT_SAMPLE_OR_NET_PNL_NOT_SUFFICIENT")
        elif not baseline_comparable or excess_return_pct_points is None:
            status = "positive_paper_evidence_but_baseline_not_comparable"
            reasons.extend(
                [
                    "SAMPLE_AT_LEAST_30_CLOSED_TRADES",
                    "POSITIVE_TEST_SEGMENT",
                    "NET_PNL_POSITIVE_AFTER_COSTS",
                    "BASELINE_NOT_COMPARABLE",
                ]
            )
        elif excess_return_pct_points <= 0:
            status = "no_evidence_of_excess_return_over_close_mark_baseline"
            reasons.append("STRATEGY_RETURN_DOES_NOT_EXCEED_COMPARABLE_BASELINE")
        else:
            status = "positive_paper_evidence_but_not_proof"
            reasons.extend(
                [
                    "SAMPLE_AT_LEAST_30_CLOSED_TRADES",
                    "POSITIVE_TEST_SEGMENT",
                    "NET_PNL_POSITIVE_AFTER_COSTS",
                    "STRATEGY_RETURN_EXCEEDS_COMPARABLE_BASELINE",
                ]
            )
    comparison_status = comparison.get("status") if isinstance(comparison.get("status"), str) else None
    if not comparison_status:
        comparison_status = "COMPARABLE" if baseline_comparable else "INSUFFICIENT_DATA"
    comparison_reasons = [str(item) for item in (comparison.get("reasons") or [])]
    return {
        "status": status,
        "reasons": reasons,
        "thresholds": thresholds,
        "closed_trade_count": closed,
        "exposure_seconds": round(exposure_seconds, 3),
        "realized_net_return_on_starting_balance_pct": round(realized_return_pct, 6) if realized_return_pct is not None else None,
        "baseline_available": bool(baseline.get("available")),
        "baseline_comparable": baseline_comparable,
        "baseline_method": baseline.get("method"),
        "aligned_strategy_comparison_return_pct": (
            round(strategy_aligned_return_pct, 6) if strategy_aligned_return_pct is not None else None
        ),
        "baseline_comparison": {
            "status": comparison_status,
            "comparable": baseline_comparable,
            "reasons": comparison_reasons,
            "period": comparison.get("period"),
            "eligible_pool_ids": comparison.get("eligible_pool_ids"),
            "eligible_pool_count": comparison.get("eligible_pool_count"),
            "included_pool_ids": comparison.get("included_pool_ids"),
            "excluded_pool_ids": comparison.get("excluded_pool_ids"),
            "aligned_cohort_pool_ids": comparison.get("aligned_cohort_pool_ids"),
            "aligned_cohort_pool_count": comparison.get("aligned_cohort_pool_count"),
            "pool_eligible_windows": comparison.get("pool_eligible_windows"),
            "excluded_pools": comparison.get("excluded_pools", []),
            "strategy_trade_exclusions": comparison.get("strategy_trade_exclusions", {}),
            "pool_set_matches": comparison.get("pool_set_matches"),
            "period_matches_report_window": comparison.get("period_matches_report_window"),
            "eligible_windows_match_report_window": comparison.get("eligible_windows_match_report_window"),
            "strategy_baseline_aligned": comparison.get("strategy_baseline_aligned"),
            "aggregation": comparison.get("aggregation"),
            "cost_assumption": comparison.get("cost_assumption") or baseline.get("cost_assumption"),
            "strategy_net_return_pct": (
                round(strategy_aligned_return_pct, 6) if strategy_aligned_return_pct is not None else None
            ),
            "baseline_net_return_pct": round(baseline_return_pct, 6) if baseline_return_pct is not None else None,
            "portfolio_realized_net_return_on_starting_balance_pct": (
                round(realized_return_pct, 6) if realized_return_pct is not None else None
            ),
            "excess_return_pct_points": excess_return_pct_points,
            "excess_return_measured": bool(baseline_comparable and excess_return_pct_points is not None),
            "strategy_return_basis": "equal_weight_per_pool_net_realized_pnl_over_entry_notional_within_eligible_window",
            "baseline_return_basis": "equal_weight_per_pool_close_mark_net_return_within_eligible_window",
            "note": (
                "Excess-return classification is emitted only when the strategy and baseline use the exact same "
                "eligible pool cohort and each pool's aligned window [max(evaluation_start, first_seen_at), common_end]. "
                "When not comparable, no excess-return claim is made."
            ),
        },
        "caveats": caveats,
        "is_proof_of_profitability": False,
    }


def build_evaluation_report(
    *,
    config: Config,
    generated_at: datetime,
    closed_trades: list[dict[str, Any]],
    open_trade: dict[str, Any] | None,
    open_position_view: dict[str, Any] | None,
    equity_curve: list[float],
    discoveries: list[dict[str, Any]],
    candles: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    scan_errors: list[str],
    counts: dict[str, int] | None = None,
    baseline_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the full forward-paper evaluation report from persisted evidence."""

    generated_at = ensure_utc(generated_at)
    starting_balance = float(config.paper.starting_balance_usd)
    metrics = compute_metrics(
        closed_trades,
        starting_balance_usd=starting_balance,
        open_unrealized_pnl_usd=(
            open_position_view.get("net_unrealized_pnl_usd") if open_position_view else None
        ),
        open_net_unrealized_pnl_usd=(
            open_position_view.get("net_unrealized_pnl_usd") if open_position_view else None
        ),
        open_gross_unrealized_pnl_usd=(
            open_position_view.get("gross_unrealized_pnl_usd") if open_position_view else None
        ),
        equity_curve=equity_curve,
        label="PAPER_FORWARD_EVALUATION",
    )

    candidate_counts = {"PAPER_BUY_CANDIDATE": 0, "HOLD_INSUFFICIENT_DATA": 0, "REJECT": 0, "NOT_ASSESSED": 0}
    for candidate in candidates:
        label = candidate.get("label") or "NOT_ASSESSED"
        candidate_counts[label] = candidate_counts.get(label, 0) + 1

    times: list[datetime] = []
    for discovery in discoveries:
        try:
            value = parse_iso(str(discovery.get("first_seen_at")))
            if value:
                times.append(value)
        except ValueError:
            pass
    for trade in closed_trades:
        try:
            value = parse_iso(str(trade.get("opened_at")))
            if value:
                times.append(value)
        except ValueError:
            pass
    if open_trade is not None:
        try:
            value = parse_iso(str(open_trade.get("opened_at")))
            if value:
                times.append(value)
        except ValueError:
            pass
    window_start = min(times) if times else generated_at
    window_end = generated_at
    if window_start > window_end:
        window_start = window_end
    segments = split_window(window_start, window_end)
    segment_reports = build_segments(closed_trades, segments, starting_balance)
    baseline = baseline_override if baseline_override is not None else baseline_report(
        discoveries,
        candles,
        config,
        window_end,
        window_start=window_start,
        closed_trades=closed_trades,
    )
    baseline = _normalize_baseline_comparison(
        baseline, discoveries, window_start, window_end
    )
    exposure = compute_exposure_seconds(closed_trades, open_trade, window_end)
    elapsed = max(0.0, (window_end - window_start).total_seconds())
    exposure_fraction = (exposure["exposure_seconds"] / elapsed) if elapsed > 0 else None
    viability = viability_assessment(
        metrics=metrics,
        segments=segment_reports,
        baseline=baseline,
        candidate_counts=candidate_counts,
        exposure_seconds=exposure["exposure_seconds"],
    )

    synthetic_flags = {bool(src.get("synthetic")) for src in sources}
    mixed_sources = len(synthetic_flags) > 1
    report_synthetic = all(synthetic_flags) if len(synthetic_flags) == 1 else None
    rules_hash = config_rules_hash(config)
    return {
        "generated_at": to_iso(generated_at),
        "scope": "FORWARD_PAPER_EVALUATION_ONLY",
        "paper_trading_only": True,
        "data_sources": sources,
        "synthetic": report_synthetic,
        "mixed_sources": mixed_sources,
        "synthetic_warning": (
            "SYNTHETIC FIXTURE DATA ONLY: sample profits here are not real market evidence."
            if report_synthetic is True else
            "MIXED SYNTHETIC AND PROVIDER SOURCES: read per-source labels before interpreting."
            if mixed_sources else None
        ),
        "rules": {
            "hash": rules_hash,
            "frozen": True,
            "tuning_performed": False,
            "note": "No threshold tuning is performed in this MVP; rules are frozen by configuration and hashed.",
            "thresholds_are_demo_values": True,
        },
        "window": {
            "start": to_iso(window_start),
            "end": to_iso(window_end),
            "seconds": round(elapsed, 3),
        },
        "sample": {
            "discovered_pools": len(discoveries),
            "candidates": len(candidates),
            "candidate_labels": candidate_counts,
            "closed_trades": len(closed_trades),
            "open_trade": bool(open_trade),
            "exposure_seconds": exposure["exposure_seconds"],
            "exposure_fraction": round(exposure_fraction, 6) if exposure_fraction is not None else None,
            "exposure_details": exposure["trades"],
            "equity_marks": max(0, len(equity_curve) - 1) if equity_curve else 0,
            "recent_scan_errors": scan_errors[:8],
            "scan_error_count": len(scan_errors),
        },
        "metrics": metrics,
        "equity_curve": [round(float(value), 8) for value in equity_curve],
        "baseline": baseline,
        "segments": {
            "method": "chronological_time_split",
            "fractions": SEGMENT_FRACTIONS,
            "no_tuning_on_test": True,
            "assignment_basis": "trade.opened_at",
            "segments": segment_reports,
        },
        "candidates": candidates,
        "viability": viability,
        "limitations": [
            "Forward paper trading is not proof of future returns or real execution quality.",
            "Sample sizes below thresholds are reported as not enough evidence.",
            "OHLCV close-mark baselines are retrospective, not executable and not point-in-time evidence; comparison uses each pool's eligible window [max(evaluation start, first_seen_at), common end] and exact same cohort. Otherwise it is not comparable.",
            "Coverage is limited to pools the adapter actually discovered; missing critical fields fail closed to HOLD/REJECT.",
            "No threshold tuning is performed; the held-out final time segment is reported without re-tuning.",
            "No live-trading, wallet, private key, or exchange credential is used anywhere in this report.",
        ],
    }
