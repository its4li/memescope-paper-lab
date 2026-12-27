from __future__ import annotations

import copy
import hashlib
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


def _baseline_cost_assumption(config: Config) -> dict[str, Any]:
    return {
        "round_trip_fee_bps": 2 * float(config.paper.taker_fee_bps),
        "round_trip_slippage_bps": 2 * float(config.paper.slippage_bps),
        "round_trip_cost_fraction": (
            2 * float(config.paper.taker_fee_bps) + 2 * float(config.paper.slippage_bps)
        ) / 10000.0,
        "note": "Simplified round-trip reduction on close marks; pool depth and intraperiod path are not modeled.",
    }


def baseline_report(
    discoveries: list[dict[str, Any]],
    candles: list[dict[str, Any]],
    config: Config,
    eval_as_of: datetime,
    *,
    window_start: datetime | None = None,
) -> dict[str, Any]:
    """Equal-weight buy-and-hold close-mark baseline over the exact evaluation period.

    The eligible universe is every locally discovered pool in the report, and the
    period boundaries are the report's exact evaluation start/end timestamps. Each
    pool's opening/closing mark is the latest complete observed candle close at or
    before the corresponding boundary. If any discovered pool lacks a usable mark
    or has missing/mismatched data, the comparison is explicitly not comparable so
    no excess-return classification can be inferred.

    This baseline is retrospective close-mark context, not point-in-time evidence.
    """

    as_of = ensure_utc(eval_as_of)
    period_start = ensure_utc(window_start) if window_start is not None else None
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
                skipped.append({"pool_id": pool_id, "pool_address": pool, "reason": "MISSING_FIRST_SEEN_AT"})
                continue
            valid_by_candle: dict[datetime, dict[str, Any]] = {}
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
                        "_complete_at": complete_at,
                        "_close": close,
                        "_observed_at": observed_at,
                    }
            series = [valid_by_candle[key] for key in sorted(valid_by_candle)]
            opening = [item for item in series if item["_complete_at"] <= period_start]
            if not opening:
                skipped.append(
                    {
                        "pool_id": pool_id,
                        "pool_address": pool,
                        "reason": "NO_OPENING_MARK_AT_OR_BEFORE_EVALUATION_START",
                    }
                )
                continue
            start_mark = opening[-1]
            closing = [item for item in series if item["_complete_at"] <= as_of]
            if not closing or closing[-1]["_complete_at"] <= period_start:
                skipped.append(
                    {
                        "pool_id": pool_id,
                        "pool_address": pool,
                        "reason": "NO_COMPLETE_CANDLE_INSIDE_EVALUATION_WINDOW",
                    }
                )
                continue
            end_mark = closing[-1]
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
                    "candle_count": len(series),
                    "first_candle_at": to_iso(start_mark["_complete_at"]),
                    "last_candle_at": to_iso(end_mark["_complete_at"]),
                    "opening_mark_completed_at": to_iso(start_mark["_complete_at"]),
                    "closing_mark_completed_at": to_iso(end_mark["_complete_at"]),
                    "opening_mark_observed_at": to_iso(start_mark["_observed_at"]),
                    "closing_mark_observed_at": to_iso(end_mark["_observed_at"]),
                    "opening_before_first_seen": start_mark["_complete_at"] < ensure_utc(first_seen),
                    "first_close_mark": first_close,
                    "last_close_mark": last_close,
                    "gross_return_pct": round(gross * 100.0, 6),
                    "net_return_pct": round(net * 100.0, 6),
                    "execution_quality": "close_mark_not_executable",
                }
            )

    included_pool_ids = sorted(pool["pool_id"] for pool in per_pool)
    excluded_pool_ids = sorted(set(eligible_pool_ids) - set(included_pool_ids))
    period = {
        "start": to_iso(period_start) if period_start is not None else None,
        "end": to_iso(as_of),
    }
    reasons: list[str] = []
    if not eligible_pool_ids:
        reasons.append("NO_DISCOVERED_POOLS")
    if period_start is None:
        reasons.append("MISSING_EVALUATION_WINDOW_START")
    elif period_start > as_of:
        reasons.append("EVALUATION_WINDOW_START_AFTER_END")
    if excluded_pool_ids:
        reasons.append("MISSING_OR_INCOMPLETE_BASELINE_DATA_FOR_POOLS")
    available = bool(per_pool)
    pool_set_matches = bool(eligible_pool_ids) and included_pool_ids == eligible_pool_ids and not skipped
    comparable = bool(
        available and pool_set_matches and period_start is not None and period_start <= as_of
    )
    if not available and not reasons:
        reasons.append("NO_VALID_COMPLETE_OHLCV_FOR_DISCOVERED_POOLS")
    comparison = {
        "comparable": comparable,
        "status": (
            "COMPARABLE" if comparable else
            "NOT_COMPARABLE" if available else
            "INSUFFICIENT_DATA"
        ),
        "reasons": reasons,
        "period": period,
        "eligible_pool_ids": eligible_pool_ids,
        "included_pool_ids": included_pool_ids,
        "excluded_pool_ids": excluded_pool_ids,
        "pool_set_matches": bool(pool_set_matches),
        "excluded_pools": skipped,
        "method": "equal_weight_buy_and_hold_close_mark",
        "mark_policy": "latest_complete_observed_candle_close_at_or_before_boundary",
        "cost_assumption": cost_assumption,
        "retrospective_close_mark": True,
        "point_in_time_evidence": False,
        "note": (
            "Comparable only when every locally discovered pool has usable complete OHLCV "
            "over the exact same evaluation start/end as the strategy report."
        ),
    }
    base_fields: dict[str, Any] = {
        "method": "equal_weight_buy_and_hold_close_mark",
        "execution_quality": "close_mark_not_executable",
        "comparable": comparable,
        "comparison_status": comparison["status"],
        "cost_assumption": cost_assumption,
        "period": period,
        "eligible_pool_ids": eligible_pool_ids,
        "included_pool_ids": included_pool_ids,
        "excluded_pool_ids": excluded_pool_ids,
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
        }
    equal_weight_gross = sum(p["gross_return_pct"] for p in per_pool) / len(per_pool)
    equal_weight_net = sum(p["net_return_pct"] for p in per_pool) / len(per_pool)
    synthetic_flags = {bool(p["synthetic"]) for p in per_pool}
    return {
        **base_fields,
        "available": True,
        "reason": None,
        "equal_weight_gross_return_pct": round(equal_weight_gross, 6),
        "equal_weight_net_return_pct": round(equal_weight_net, 6),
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
    """True only when the baseline covers the same period and exact same pool set."""

    if not isinstance(baseline, dict) or not baseline.get("available"):
        return False
    comparison = baseline.get("comparison")
    if not isinstance(comparison, dict):
        return False
    eligible = comparison.get("eligible_pool_ids")
    included = comparison.get("included_pool_ids")
    return bool(
        comparison.get("comparable") is True
        and comparison.get("period_matches_report_window", True) is True
        and comparison.get("pool_set_matches") is True
        and isinstance(eligible, list)
        and bool(eligible)
        and eligible == included
        and not comparison.get("excluded_pool_ids")
        and not comparison.get("excluded_pools")
    )


def _normalize_baseline_comparison(
    baseline: dict[str, Any],
    discoveries: list[dict[str, Any]],
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    """Re-check a computed/overridden baseline against this report window and pool set."""

    if not isinstance(baseline, dict):
        return baseline
    normalized = copy.deepcopy(baseline)
    comparison = (
        dict(normalized.get("comparison"))
        if isinstance(normalized.get("comparison"), dict)
        else {}
    )
    reasons = [str(item) for item in (comparison.get("reasons") or [])]
    expected_ids = sorted(
        {
            f"{discovery.get('chain')}:{discovery.get('pool_address')}"
            for discovery in discoveries
            if isinstance(discovery, dict)
            and discovery.get("chain") is not None
            and discovery.get("pool_address") is not None
        }
    )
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
    comparable = bool(
        normalized.get("available")
        and comparison.get("comparable") is True
        and period_matches
        and pool_set_matches
    )
    comparison["comparable"] = comparable
    if comparable:
        comparison["status"] = "COMPARABLE"
    elif normalized.get("available") or comparison.get("eligible_pool_ids"):
        comparison["status"] = "NOT_COMPARABLE"
    else:
        comparison["status"] = "INSUFFICIENT_DATA"
    comparison["reasons"] = sorted(set(reasons))
    comparison["period_matches_report_window"] = period_matches
    comparison["pool_set_matches"] = pool_set_matches
    comparison["expected_strategy_pool_ids"] = expected_ids
    if not isinstance(comparison.get("period"), dict):
        comparison["period"] = {
            "start": to_iso(window_start),
            "end": to_iso(window_end),
        }
    normalized["comparison"] = comparison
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
    if baseline_comparable and baseline.get("equal_weight_net_return_pct") is not None:
        baseline_return_pct = float(baseline["equal_weight_net_return_pct"])
    excess_return_pct_points = None
    if baseline_comparable and realized_return_pct is not None and baseline_return_pct is not None:
        excess_return_pct_points = round(realized_return_pct - baseline_return_pct, 6)
    caveats = [
        "Paper trading only; no real orders, fills, or execution guarantees.",
        "Results are descriptive and not proof of future returns.",
        "OHLCV close-mark baselines are not executable prices and are retrospective, not point-in-time evidence.",
        "Thresholds (score 65, 14% stop-loss) are unvalidated demo settings.",
        "Excess-return classification requires identical evaluation window and exact same pool set; otherwise it is not comparable.",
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
        "baseline_comparison": {
            "status": comparison_status,
            "comparable": baseline_comparable,
            "reasons": comparison_reasons,
            "period": comparison.get("period"),
            "eligible_pool_ids": comparison.get("eligible_pool_ids"),
            "included_pool_ids": comparison.get("included_pool_ids"),
            "excluded_pool_ids": comparison.get("excluded_pool_ids"),
            "excluded_pools": comparison.get("excluded_pools", []),
            "pool_set_matches": comparison.get("pool_set_matches"),
            "period_matches_report_window": comparison.get("period_matches_report_window"),
            "cost_assumption": comparison.get("cost_assumption") or baseline.get("cost_assumption"),
            "strategy_net_return_pct": round(realized_return_pct, 6) if realized_return_pct is not None else None,
            "baseline_net_return_pct": round(baseline_return_pct, 6) if baseline_return_pct is not None else None,
            "excess_return_pct_points": excess_return_pct_points,
            "excess_return_measured": bool(baseline_comparable and excess_return_pct_points is not None),
            "note": (
                "Excess-return classification uses the identical evaluation window and exact same pool set. "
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
        discoveries, candles, config, window_end, window_start=window_start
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
            "OHLCV close-mark baselines are retrospective, not executable and not point-in-time evidence; comparison requires the exact same evaluation window and pool set, otherwise it is not comparable.",
            "Coverage is limited to pools the adapter actually discovered; missing critical fields fail closed to HOLD/REJECT.",
            "No threshold tuning is performed; the held-out final time segment is reported without re-tuning.",
            "No live-trading, wallet, private key, or exchange credential is used anywhere in this report.",
        ],
    }
