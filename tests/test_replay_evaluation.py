from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from memescope.backtest import BacktestEngine
from memescope.evaluation import (
    baseline_report,
    build_evaluation_report,
    config_rules_hash,
    compute_exposure_seconds,
    split_window,
)
from memescope.models import to_iso
from memescope.providers.demo import build_demo_snapshots
from memescope.providers.demo_history import build_demo_history
from memescope.replay import build_provider_replay_bars
from tests.helpers import FIXED_NOW, by_symbol, clone

T0 = FIXED_NOW


def provider_snapshot(*, observed_at=T0, fetched_at=None, source="fixture_provider", synthetic=False):
    base = by_symbol(build_demo_snapshots(now=T0), "SYN-GOOD")
    snap = clone(base)
    snap.source = source
    snap.synthetic = synthetic
    snap.observed_at = observed_at
    snap.fetched_at = fetched_at or observed_at
    for field in snap.fields.values():
        field.observed_at = observed_at
        field.source = source
        field.synthetic = synthetic
        field.chain = snap.chain
        field.token_address = snap.token_address
        field.pair_address = snap.pair_address
    snap.fields["pair_created_at"].value = to_iso(observed_at - timedelta(hours=2))
    return snap


def candle_row(
    snap,
    *,
    candle_at,
    observed_at,
    interval_seconds=300,
    open_p=1.0,
    high_p=1.1,
    low_p=0.9,
    close_p=1.05,
    volume=100.0,
    synthetic=False,
    provider="fixture_provider",
    chain="solana",
):
    return {
        "chain": chain,
        "pool_address": snap.pair_address,
        "token_address": snap.token_address,
        "provider": provider,
        "synthetic": synthetic,
        "candle_at": to_iso(candle_at),
        "observed_at": to_iso(observed_at),
        "interval_seconds": interval_seconds,
        "open": open_p,
        "high": max(high_p, open_p, close_p),
        "low": min(low_p, open_p, close_p),
        "close": close_p,
        "volume": volume,
    }


def test_replay_requires_local_discovery_and_preserves_observation_timestamps(config):
    snap = provider_snapshot(observed_at=T0)
    candles = [
        candle_row(snap, candle_at=T0 - timedelta(seconds=300), observed_at=T0, close_p=1.0),
        candle_row(snap, candle_at=T0, observed_at=T0, close_p=1.2),
    ]
    bars, errors = build_provider_replay_bars(
        chain="solana", discoveries=[snap], candles=candles, replay_as_of=T0 + timedelta(seconds=600)
    )
    assert errors == []
    assert len(bars) == 2
    assert [bar.timestamp for bar in bars] == [T0, T0 + timedelta(seconds=300)]
    assert all(bar.synthetic is False for bar in bars)
    assert all(bar.source == "fixture_provider" for bar in bars)
    first, second = bars
    # Discovery snapshot-level times are untouched by replay assembly.
    assert first.snapshot.observed_at == T0
    assert first.snapshot.fetched_at == T0
    # Non-price discovery fields keep their original observed_at.
    assert second.snapshot.fields["top10_holder_pct"].observed_at == T0
    assert second.snapshot.fields["liquidity_usd"].observed_at == T0
    # The close mark keeps the candle's original local receipt timestamp; the
    # bucket-close decision time is recorded separately and never overwrites it.
    assert first.snapshot.fields["price_usd"].observed_at == T0
    assert second.snapshot.fields["price_usd"].observed_at == T0
    assert second.snapshot.fields["price_usd"].source_timestamp == T0
    assert second.snapshot.raw["replay"]["candle_complete_at"] == to_iso(T0 + timedelta(seconds=300))
    assert second.snapshot.raw["replay"]["decision_time"] == to_iso(T0 + timedelta(seconds=300))
    assert second.snapshot.raw["replay"]["ohlcv_observed_at"] == to_iso(T0)
    assert second.snapshot.raw["replay"]["point_in_time_available"] is True
    assert second.snapshot.fetched_at == T0
    assert second.snapshot.fields["price_usd"].value == 1.2
    assert "not a guaranteed executable price" in second.snapshot.fields["price_usd"].note
    assert second.snapshot.raw["replay"]["ohlcv_is_discovery_evidence"] is False
    assert second.snapshot.raw["replay"]["price_is_execution_guarantee"] is False
    decision_snapshot = BacktestEngine(config)._point_in_time_snapshot(
        second, second.timestamp, second.close
    )
    assert decision_snapshot.fields["price_usd"].observed_at == T0

    report = BacktestEngine(config).run(bars, allow_provider_history=True)
    assert report["synthetic"] is False
    assert report["mode"] == "PROVIDER_HISTORICAL_REPLAY"
    assert report["data_source"] == "fixture_provider"
    assert report["reconciled"] is True
    # At T0+300 the discovery snapshot is 300s old (>120s stale limit), so the decision fails closed.
    assert report["decisions"][1]["label"] == "HOLD_INSUFFICIENT_DATA"
    assert any("STALE" in reason for reason in report["decisions"][1]["reasons"])
    assert report["trades"] == []  # stale liquidity blocks the entry; no fabricated fill


def test_ohlcv_alone_cannot_be_mistaken_for_a_discovery_record(config):
    snap = provider_snapshot(observed_at=T0)
    candles = [
        candle_row(snap, candle_at=T0 - timedelta(seconds=300), observed_at=T0),
        candle_row(snap, candle_at=T0, observed_at=T0),
    ]
    bars, errors = build_provider_replay_bars(
        chain="solana", discoveries=[], candles=candles, replay_as_of=T0 + timedelta(seconds=600)
    )
    assert bars == []
    assert any("REPLAY_NO_LOCAL_DISCOVERY_RECORD" in error for error in errors)


def test_candle_received_after_decision_time_cannot_affect_that_decision():
    decision_time = datetime(2026, 1, 15, 12, 5, tzinfo=timezone.utc)
    snap = provider_snapshot(observed_at=decision_time - timedelta(minutes=5))
    # Candle interval closes exactly at 12:05Z, but it was first received at 12:10Z.
    late_candle = candle_row(
        snap,
        candle_at=decision_time - timedelta(seconds=300),
        observed_at=decision_time + timedelta(seconds=300),
        close_p=1.2,
    )
    bars, errors = build_provider_replay_bars(
        chain="solana",
        discoveries=[snap],
        candles=[late_candle],
        replay_as_of=decision_time + timedelta(minutes=30),
    )
    assert bars == []
    assert any("REPLAY_CANDLE_OBSERVED_AFTER_DECISION_SKIPPED" in error for error in errors)

    # Boundary checks: available before and exactly at decision time are usable;
    # received even one second after the decision is not.
    for offset_seconds, should_include in (
        (-1, True),
        (0, True),
        (1, False),
    ):
        received = decision_time + timedelta(seconds=offset_seconds)
        candle = candle_row(
            snap,
            candle_at=decision_time - timedelta(seconds=300),
            observed_at=received,
            close_p=1.05,
        )
        bars, errors = build_provider_replay_bars(
            chain="solana",
            discoveries=[snap],
            candles=[candle],
            replay_as_of=decision_time + timedelta(minutes=30),
        )
        if should_include:
            assert len(bars) == 1, errors
            assert bars[0].timestamp == decision_time
            assert bars[0].snapshot.fields["price_usd"].observed_at == received
            assert errors == []
        else:
            assert bars == []
            assert any("REPLAY_CANDLE_OBSERVED_AFTER_DECISION_SKIPPED" in error for error in errors)

    # The 12:05Z decision sees only the earlier candle; the later one arrives at
    # 12:10Z and must not leak into the 12:05Z bar.
    earlier_close = candle_row(
        snap,
        candle_at=decision_time - timedelta(seconds=300),
        observed_at=decision_time,
        close_p=1.0,
    )
    later_candle = candle_row(
        snap,
        candle_at=decision_time,
        observed_at=decision_time + timedelta(seconds=300),
        close_p=1.5,
    )
    bars, errors = build_provider_replay_bars(
        chain="solana",
        discoveries=[snap],
        candles=[later_candle, earlier_close],
        replay_as_of=decision_time + timedelta(minutes=30),
    )
    assert errors == []
    assert [(bar.timestamp, bar.close) for bar in bars] == [
        (decision_time, 1.0),
        (decision_time + timedelta(seconds=300), 1.5),
    ]


def test_incomplete_candle_interval_is_rejected_at_decision_time():
    decision_time = datetime(2026, 1, 15, 12, 5, tzinfo=timezone.utc)
    snap = provider_snapshot(observed_at=decision_time - timedelta(minutes=5))
    incomplete = candle_row(
        snap,
        candle_at=decision_time - timedelta(seconds=120),
        observed_at=decision_time,
        close_p=1.05,
    )
    # Bucket closes at 12:05:00 + 180s, after replay_as_of=12:05:00.
    bars, errors = build_provider_replay_bars(
        chain="solana",
        discoveries=[snap],
        candles=[incomplete],
        replay_as_of=decision_time,
    )
    assert bars == []
    assert any("REPLAY_CANDLE_FUTURE_BUCKET_SKIPPED" in error for error in errors)


def test_retrospective_candle_without_availability_is_not_used_as_pit_data():
    snap = provider_snapshot(observed_at=T0)
    retrospective = candle_row(
        snap, candle_at=T0 - timedelta(seconds=300), observed_at=T0
    )
    retrospective["observed_at"] = None
    bars, errors = build_provider_replay_bars(
        chain="solana",
        discoveries=[snap],
        candles=[retrospective],
        replay_as_of=T0 + timedelta(seconds=600),
    )
    assert bars == []
    assert any("REPLAY_CANDLE_RETROSPECTIVE_NO_OBSERVED_AT_SKIPPED" in error for error in errors)


def test_future_discovery_snapshot_is_not_used_for_earlier_candles():
    future_snap = provider_snapshot(observed_at=T0 + timedelta(seconds=200))
    candles = [
        candle_row(future_snap, candle_at=T0 - timedelta(seconds=300), observed_at=T0, close_p=1.0),
        candle_row(future_snap, candle_at=T0, observed_at=T0, close_p=1.2),
    ]
    bars, errors = build_provider_replay_bars(
        chain="solana",
        discoveries=[future_snap],
        candles=candles,
        replay_as_of=T0 + timedelta(seconds=600),
    )
    assert len(bars) == 1
    assert bars[0].timestamp == T0 + timedelta(seconds=300)
    assert bars[0].snapshot.observed_at == T0 + timedelta(seconds=200)
    assert any("REPLAY_NO_DISCOVERY_AT_OR_BEFORE_DECISION" in error for error in errors)


def test_future_mismatched_and_after_as_of_candles_are_rejected():
    snap = provider_snapshot(observed_at=T0)
    cases = [
        (candle_row(snap, candle_at=T0, observed_at=T0 + timedelta(seconds=900)), T0 + timedelta(seconds=600), "REPLAY_CANDLE_OBSERVED_AFTER_REPLAY_AS_OF"),
        (candle_row(snap, candle_at=T0 + timedelta(seconds=600), observed_at=T0 + timedelta(seconds=600), close_p=1.2), T0 + timedelta(seconds=600), "REPLAY_CANDLE_FUTURE_BUCKET_SKIPPED"),
        (candle_row(snap, candle_at=T0, observed_at=T0, chain="ethereum"), T0 + timedelta(seconds=600), "REPLAY_CHAIN_MISMATCH_SKIPPED"),
    ]
    for candle, as_of, expected_error in cases:
        bars, errors = build_provider_replay_bars(
            chain="solana", discoveries=[snap], candles=[candle], replay_as_of=as_of
        )
        assert bars == []
        assert any(expected_error in error for error in errors), (expected_error, errors)

    wrong_token = provider_snapshot(observed_at=T0)
    wrong_token.token_address = "So11111111111111111111111111111111111111112"
    candle = candle_row(snap, candle_at=T0, observed_at=T0)
    bars, errors = build_provider_replay_bars(
        chain="solana", discoveries=[wrong_token], candles=[candle], replay_as_of=T0 + timedelta(seconds=600)
    )
    assert bars == []
    assert any("REPLAY_TOKEN_OR_SOURCE_MISMATCH_SKIPPED" in error for error in errors)


def test_mixed_synthetic_and_provider_history_requires_single_label(config):
    provider_bar = build_provider_replay_bars(
        chain="solana",
        discoveries=[provider_snapshot(observed_at=T0)],
        candles=[candle_row(provider_snapshot(observed_at=T0), candle_at=T0 - timedelta(seconds=300), observed_at=T0)],
        replay_as_of=T0 + timedelta(seconds=600),
    )[0][0]
    synthetic_bar = build_demo_history(bars=3)[0]
    with pytest.raises(ValueError, match="Mixed synthetic and provider"):
        BacktestEngine(config).run([provider_bar, synthetic_bar], allow_provider_history=True)
    # Default (synthetic-only) mode still refuses non-synthetic history.
    with pytest.raises(ValueError, match="synthetic"):
        BacktestEngine(config).run([provider_bar])


def _discovery(pool: str, *, first_seen=T0, synthetic=True, symbol="SYN"):
    return {
        "chain": "solana",
        "pool_address": pool,
        "token_address": "token-" + pool,
        "symbol": symbol,
        "first_provider": "fixture_provider",
        "last_provider": "fixture_provider",
        "first_seen_at": to_iso(first_seen),
        "last_seen_at": to_iso(first_seen),
        "synthetic": synthetic,
    }


def _candle(pool: str, *, candle_at, close, observed_at=None, synthetic=True, provider="fixture_provider", interval=300, chain="solana"):
    return {
        "chain": chain,
        "pool_address": pool,
        "token_address": "token-" + pool,
        "provider": provider,
        "synthetic": synthetic,
        "candle_at": to_iso(candle_at),
        "interval_seconds": interval,
        "observed_at": to_iso(observed_at or (candle_at + timedelta(seconds=interval))),
        "open": close,
        "high": close * 1.01,
        "low": close * 0.99,
        "close": close,
        "volume": 100.0,
    }


def _report(config, **overrides):
    values = {
        "config": config,
        "generated_at": T0 + timedelta(seconds=1000),
        "closed_trades": [],
        "open_trade": None,
        "open_position_view": None,
        "equity_curve": [30.0],
        "discoveries": [_discovery("pool1")],
        "candles": [],
        "candidates": [
            {"symbol": "SYN-HELD", "label": "HOLD_INSUFFICIENT_DATA", "score": 70, "pool_address": "pool1", "first_seen_at": to_iso(T0)},
            {"symbol": "SYN-REJ", "label": "REJECT", "score": 40, "pool_address": "pool2", "first_seen_at": to_iso(T0)},
        ],
        "sources": [{"source": "fixture_provider", "synthetic": True, "snapshot_count": 4, "raw_response_count": 2, "ohlcv_candle_count": 10}],
        "scan_errors": ["scan #1: PROVIDER_TIMEOUT"],
    }
    values.update(overrides)
    return build_evaluation_report(**values)


def test_evaluation_with_zero_trades_is_not_enough_evidence_and_keeps_all_candidates(config):
    report = _report(config)
    assert report["synthetic"] is True
    assert "SYNTHETIC" in report["synthetic_warning"]
    assert report["sample"]["discovered_pools"] == 1
    assert report["sample"]["candidates"] == 2
    assert report["sample"]["candidate_labels"]["HOLD_INSUFFICIENT_DATA"] == 1
    assert report["sample"]["candidate_labels"]["REJECT"] == 1
    assert [c["label"] for c in report["candidates"]] == ["HOLD_INSUFFICIENT_DATA", "REJECT"]
    assert report["metrics"]["closed_trade_count"] == 0
    assert report["viability"]["status"] == "not_enough_evidence_to_assess_profitability"
    assert "NO_CLOSED_PAPER_TRADES" in report["viability"]["reasons"]
    assert "DISCOVERED_POOLS_HELD_ON_MISSING_OR_UNVERIFIED_CRITICAL_DATA" in report["viability"]["reasons"]
    assert report["viability"]["is_proof_of_profitability"] is False
    assert report["baseline"]["available"] is False
    assert report["rules"]["frozen"] is True
    assert report["rules"]["tuning_performed"] is False
    assert len(report["rules"]["hash"]) == 64
    assert report["rules"]["hash"] == config_rules_hash(config)
    assert all(seg["closed_trade_count"] == 0 for seg in report["segments"]["segments"])


def test_exposure_and_marked_to_market_drawdown_reconcile_with_ledger_metrics(config):
    closed = [
        {"id": 1, "opened_at": to_iso(T0 + timedelta(seconds=10)), "closed_at": to_iso(T0 + timedelta(seconds=110)), "realized_pnl_usd": 3.0, "symbol": "SYN", "pair_address": "pool1"},
        {"id": 2, "opened_at": to_iso(T0 + timedelta(seconds=200)), "closed_at": to_iso(T0 + timedelta(seconds=300)), "realized_pnl_usd": -1.0, "symbol": "SYN", "pair_address": "pool1"},
    ]
    open_trade = {"id": 3, "opened_at": to_iso(T0 + timedelta(seconds=800)), "status": "OPEN", "symbol": "SYN", "pair_address": "pool1"}
    open_view = {"net_unrealized_pnl_usd": 0.5, "gross_unrealized_pnl_usd": 0.6}
    report = _report(
        config,
        closed_trades=closed,
        open_trade=open_trade,
        open_position_view=open_view,
        equity_curve=[30.0, 33.0, 30.5, 31.0, 28.0, 31.0],
    )
    assert report["metrics"]["net_pnl_after_assumed_costs_usd"] == 2.0
    assert report["metrics"]["win_rate"] == 0.5
    assert report["metrics"]["average_win_usd"] == 3.0
    assert report["metrics"]["average_loss_usd"] == -1.0
    assert report["metrics"]["profit_factor"] == 3.0
    assert report["metrics"]["open_net_unrealized_pnl_usd"] == 0.5
    assert report["metrics"]["open_gross_unrealized_pnl_usd"] == 0.6
    # 100s + 100s closed exposure + 200s open exposure to generated_at.
    assert report["sample"]["exposure_seconds"] == pytest.approx(400.0)
    assert report["sample"]["exposure_fraction"] == pytest.approx(0.4)
    # Peak 33 -> trough 28 = 5 USD drawdown, marked-to-market from the equity series.
    assert report["metrics"]["max_drawdown_usd"] == pytest.approx(5.0)
    assert report["metrics"]["max_drawdown_pct"] == pytest.approx(5.0 / 33.0 * 100.0)
    assert report["metrics"]["max_drawdown_source"] == "PORTFOLIO_EQUITY_AT_MARKS"
    assert report["metrics"]["closed_trades_only_max_drawdown_usd"] == pytest.approx(1.0)


def test_exposure_helper_ignores_invalid_intervals_and_counts_open_position():
    closed = [{"id": 1, "opened_at": to_iso(T0 + timedelta(seconds=10)), "closed_at": to_iso(T0 + timedelta(seconds=40))}]
    open_trade = {"id": 2, "opened_at": to_iso(T0 + timedelta(seconds=70))}
    result = compute_exposure_seconds(closed, open_trade, T0 + timedelta(seconds=100))
    assert result["exposure_seconds"] == pytest.approx(30.0 + 30.0)
    assert len(result["trades"]) == 2


def test_baseline_uses_complete_observed_candles_after_local_discovery_only(config):
    as_of = T0 + timedelta(seconds=3000)
    discoveries = [
        _discovery("pool1", first_seen=T0, synthetic=True),
        _discovery("pool2", first_seen=T0, synthetic=True),
        _discovery("pool3", first_seen=T0, synthetic=True),
    ]
    candles = [
        # pool1: candle before first_seen excluded; valid 1.0 -> 1.2; wrong synthetic label excluded.
        _candle("pool1", candle_at=T0 - timedelta(seconds=900), close=2.0, synthetic=True),
        _candle("pool1", candle_at=T0, close=1.0, synthetic=True),
        _candle("pool1", candle_at=T0 + timedelta(seconds=600), close=1.2, synthetic=True),
        _candle("pool1", candle_at=T0 + timedelta(seconds=900), close=5.0, synthetic=False),
        # pool1: candle observed after as_of excluded even if bucket is old.
        _candle("pool1", candle_at=T0 + timedelta(seconds=1200), close=9.0, observed_at=as_of + timedelta(seconds=10), synthetic=True),
        # pool2: valid 1.0 -> 0.9.
        _candle("pool2", candle_at=T0, close=1.0, synthetic=True),
        _candle("pool2", candle_at=T0 + timedelta(seconds=600), close=0.9, synthetic=True),
        # pool2 wrong chain ignored as a third pool? candles dict has no pool3 -> skipped.
    ]
    baseline = baseline_report(
        discoveries,
        candles,
        config,
        as_of,
        window_start=T0,
    )
    assert baseline["available"] is True
    assert baseline["execution_quality"] == "close_mark_not_executable"
    assert baseline["pool_count"] == 2
    assert baseline["synthetic"] is True
    assert baseline["retrospective_close_mark"] is True
    assert baseline["point_in_time_evidence"] is False
    comparison = baseline["comparison"]
    assert comparison["comparable"] is False
    assert comparison["status"] == "NOT_COMPARABLE"
    assert comparison["eligible_pool_ids"] == ["solana:pool1", "solana:pool2", "solana:pool3"]
    assert comparison["included_pool_ids"] == ["solana:pool1", "solana:pool2"]
    assert comparison["excluded_pool_ids"] == ["solana:pool3"]
    assert comparison["period"] == {
        "start": to_iso(T0),
        "end": to_iso(as_of),
    }
    assert comparison["pool_eligible_windows"]["solana:pool1"]["start"] == to_iso(T0)
    assert comparison["pool_eligible_windows"]["solana:pool2"]["start"] == to_iso(T0)
    assert "MISSING_OR_INCOMPLETE_BASELINE_DATA_FOR_POOLS" in comparison["reasons"]
    assert comparison["cost_assumption"]["round_trip_fee_bps"] == 200.0
    assert comparison["cost_assumption"]["round_trip_slippage_bps"] == 150.0
    assert comparison["cost_assumption"]["model"] == "CONFIGURED_DEMO_BASELINE_COST_ASSUMPTION"
    assert comparison["cost_assumption"]["calibrated_against_fills"] is False
    assert comparison["cost_assumption"]["cost_scope"] == "PARTIAL_ESTIMATE_NOT_ALL_IN"
    assert comparison["cost_assumption"]["network_fee_usd"] is None
    assert comparison["cost_assumption"]["network_fee_treatment"] == "UNKNOWN_NOT_INCLUDED_NO_SOL_USD_CONVERSION_OR_SETTLEMENT"
    assert comparison["cost_assumption"]["real_fill_reconciliation"] == "UNAVAILABLE_NO_EXECUTED_FILLS_IN_PAPER_MODE"
    pools = {pool["pool_address"]: pool for pool in baseline["pools"]}
    cost = (2 * 100.0 + 2 * 75.0) / 10000.0
    assert pools["pool1"]["pre_eligible_candles_excluded"] == 1
    assert pools["pool1"]["opening_before_first_seen"] is False
    assert pools["pool1"]["gross_return_pct"] == pytest.approx(20.0)
    assert pools["pool1"]["net_return_pct"] == pytest.approx(((1.2 * (1 - cost)) - 1) * 100.0)
    assert pools["pool2"]["net_return_pct"] == pytest.approx(((0.9 * (1 - cost)) - 1) * 100.0)
    expected_equal = (
        pools["pool1"]["net_return_pct"] + pools["pool2"]["net_return_pct"]
    ) / 2
    assert baseline["equal_weight_net_return_pct"] == pytest.approx(expected_equal)
    assert any(item["pool_address"] == "pool3" for item in baseline["skipped_pools"])
    assert "not guaranteed executable" in baseline["not_executable_warning"]


def test_baseline_marks_synthetic_warning_when_only_synthetic_sources(config):
    # The strategy report keeps synthetic labels; blending is flagged rather than hidden.
    mixed = _report(
        config,
        sources=[
            {"source": "synthetic_demo", "synthetic": True, "snapshot_count": 9, "raw_response_count": 0, "ohlcv_candle_count": 0},
            {"source": "geckoterminal_keyless", "synthetic": False, "snapshot_count": 2, "raw_response_count": 1, "ohlcv_candle_count": 3},
        ],
    )
    assert mixed["mixed_sources"] is True
    assert mixed["synthetic"] is None
    assert "MIXED SYNTHETIC" in mixed["synthetic_warning"]


def test_chronological_split_and_segments_do_not_tune_on_test_period(config):
    window_start = T0
    window_end = T0 + timedelta(seconds=1000)
    segments = split_window(window_start, window_end)
    assert segments[0]["end"] == T0 + timedelta(seconds=600)
    assert segments[1]["end"] == T0 + timedelta(seconds=800)
    closed = [
        {"id": 1, "opened_at": to_iso(T0 + timedelta(seconds=100)), "closed_at": to_iso(T0 + timedelta(seconds=200)), "realized_pnl_usd": 1.0, "pair_address": "pool1"},
        {"id": 2, "opened_at": to_iso(T0 + timedelta(seconds=700)), "closed_at": to_iso(T0 + timedelta(seconds=750)), "realized_pnl_usd": 2.0, "pair_address": "pool1"},
        {"id": 3, "opened_at": to_iso(T0 + timedelta(seconds=900)), "closed_at": to_iso(T0 + timedelta(seconds=950)), "realized_pnl_usd": -0.5, "pair_address": "pool1"},
    ]
    report = _report(config, closed_trades=closed, generated_at=window_end, equity_curve=[30.0, 31.0, 33.0, 32.5])
    segments_out = {seg["name"]: seg for seg in report["segments"]["segments"]}
    assert segments_out["train"]["closed_trade_count"] == 1
    assert segments_out["train"]["net_pnl_after_assumed_costs_usd"] == 1.0
    assert segments_out["validation"]["closed_trade_count"] == 1
    assert segments_out["validation"]["net_pnl_after_assumed_costs_usd"] == 2.0
    assert segments_out["test"]["closed_trade_count"] == 1
    assert segments_out["test"]["net_pnl_after_assumed_costs_usd"] == -0.5
    assert report["segments"]["no_tuning_on_test"] is True
    assert report["rules"]["tuning_performed"] is False
    assert report["rules"]["frozen"] is True


def test_viability_requires_sample_and_out_of_sample_evidence_not_profit_claim(config):
    small = _report(
        config,
        closed_trades=[
            {"id": 1, "opened_at": to_iso(T0 + timedelta(seconds=10)), "closed_at": to_iso(T0 + timedelta(seconds=20)), "realized_pnl_usd": 1.0}
        ],
        equity_curve=[30.0, 31.0],
    )
    assert small["viability"]["status"] == "not_enough_evidence_to_assess_profitability"
    assert "CLOSED_TRADE_SAMPLE_BELOW_30" in small["viability"]["reasons"]

    trades = []
    for index in range(50):
        opened = T0 + timedelta(seconds=index * 2)
        trades.append(
            {
                "id": index + 1,
                "opened_at": to_iso(opened),
                "closed_at": to_iso(opened + timedelta(seconds=1)),
                "realized_pnl_usd": 1.0,
            }
        )
    large = _report(
        config,
        closed_trades=trades,
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i for i in range(1, 51)],
    )
    # 50 wins spread across the window: train 30, validation 10, test 10, no baseline candles -> not comparable.
    assert large["viability"]["closed_trade_count"] == 50
    assert large["viability"]["baseline_comparable"] is False
    assert large["viability"]["status"] == "positive_paper_evidence_but_baseline_not_comparable"
    assert "BASELINE_NOT_COMPARABLE" in large["viability"]["reasons"]
    assert large["viability"]["baseline_comparison"]["excess_return_measured"] is False
    assert large["viability"]["baseline_comparison"]["excess_return_pct_points"] is None
    assert large["viability"]["is_proof_of_profitability"] is False
    assert any("not proof" in caveat.lower() for caveat in large["viability"]["caveats"])


def _winning_trades(
    count=50,
    pnl=1.0,
    *,
    pool="pool1",
    chain="solana",
    entry_notional=6.0,
    start_offset=0,
):
    trades = []
    for index in range(count):
        opened = T0 + timedelta(seconds=start_offset + index * 2)
        trades.append(
            {
                "id": index + 1,
                "chain": chain,
                "pair_address": pool,
                "opened_at": to_iso(opened),
                "closed_at": to_iso(opened + timedelta(seconds=1)),
                "realized_pnl_usd": pnl,
                "entry_notional_usd": entry_notional,
            }
        )
    return trades


def test_comparable_same_window_same_pool_baseline_supports_excess_return_classification(config):
    report = _report(
        config,
        closed_trades=_winning_trades(),
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i for i in range(1, 51)],
        candles=[
            _candle(
                "pool1",
                candle_at=T0,
                observed_at=T0 + timedelta(seconds=10),
                close=1.0,
                interval=10,
            ),
            _candle(
                "pool1",
                candle_at=T0 + timedelta(seconds=40),
                observed_at=T0 + timedelta(seconds=50),
                close=1.01,
                interval=10,
            ),
        ],
    )
    baseline = report["baseline"]
    assert baseline["available"] is True
    assert baseline["comparison"]["comparable"] is True
    assert baseline["comparison"]["status"] == "COMPARABLE"
    assert baseline["comparison"]["pool_set_matches"] is True
    assert baseline["comparison"]["eligible_pool_ids"] == ["solana:pool1"]
    assert baseline["comparison"]["eligible_pool_count"] == 1
    assert baseline["comparison"]["included_pool_ids"] == ["solana:pool1"]
    assert baseline["comparison"]["aligned_cohort_pool_ids"] == ["solana:pool1"]
    assert baseline["comparison"]["aligned_cohort_pool_count"] == 1
    assert baseline["comparison"]["excluded_pool_ids"] == []
    assert baseline["comparison"]["period"] == {
        "start": report["window"]["start"],
        "end": report["window"]["end"],
    }
    assert baseline["comparison"]["period_matches_report_window"] is True
    assert baseline["comparison"]["eligible_windows_match_report_window"] is True
    assert baseline["comparison"]["pool_eligible_windows"]["solana:pool1"] == {
        "start": to_iso(T0),
        "end": to_iso(T0 + timedelta(seconds=100)),
        "basis": "max(configured_evaluation_start, first_seen_at)",
    }
    assert baseline["comparison"]["strategy_baseline_aligned"] is True
    assert baseline["comparison"]["aggregation"]["method"] == "equal_weight_across_aligned_cohort"
    assert baseline["comparison"]["strategy_equal_weight_net_return_pct"] == pytest.approx(50.0 / 300.0 * 100.0)
    pool_entry = baseline["pools"][0]
    assert pool_entry["eligible_start"] == to_iso(T0)
    assert pool_entry["eligible_end"] == to_iso(T0 + timedelta(seconds=100))
    assert pool_entry["strategy_net_return_pct"] == pytest.approx(50.0 / 300.0 * 100.0)
    assert baseline["point_in_time_evidence"] is False
    assert baseline["retrospective_close_mark"] is True
    viability = report["viability"]
    assert viability["baseline_comparable"] is True
    assert viability["baseline_comparison"]["excess_return_measured"] is True
    assert viability["baseline_comparison"]["excess_return_pct_points"] > 0
    assert viability["baseline_comparison"]["strategy_net_return_pct"] == pytest.approx(50.0 / 300.0 * 100.0)
    assert viability["aligned_strategy_comparison_return_pct"] == pytest.approx(50.0 / 300.0 * 100.0)
    assert viability["status"] == "positive_paper_evidence_but_not_proof"
    assert "STRATEGY_RETURN_EXCEEDS_COMPARABLE_BASELINE" in viability["reasons"]


def test_comparable_baseline_with_higher_return_yields_no_excess_return_classification(config):
    report = _report(
        config,
        closed_trades=_winning_trades(pnl=0.01),
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i * 0.01 for i in range(1, 51)],
        candles=[
            _candle(
                "pool1",
                candle_at=T0,
                observed_at=T0 + timedelta(seconds=10),
                close=1.0,
                interval=10,
            ),
            _candle(
                "pool1",
                candle_at=T0 + timedelta(seconds=40),
                observed_at=T0 + timedelta(seconds=50),
                close=2.0,
                interval=10,
            ),
        ],
    )
    assert report["baseline"]["comparison"]["comparable"] is True
    assert report["viability"]["baseline_comparable"] is True
    assert report["viability"]["baseline_comparison"]["excess_return_measured"] is True
    assert report["viability"]["baseline_comparison"]["excess_return_pct_points"] < 0
    assert report["viability"]["status"] == "no_evidence_of_excess_return_over_close_mark_baseline"
    assert "STRATEGY_RETURN_DOES_NOT_EXCEED_COMPARABLE_BASELINE" in report["viability"]["reasons"]


def test_mismatched_baseline_period_or_pool_set_cannot_yield_excess_return_classification(config):
    # Period mismatch: baseline computed for a different evaluation start.
    mismatched_period = baseline_report(
        [_discovery("pool1")],
        [
            _candle(
                "pool1",
                candle_at=T0,
                observed_at=T0 + timedelta(seconds=10),
                close=1.0,
                interval=10,
            ),
            _candle(
                "pool1",
                candle_at=T0 + timedelta(seconds=40),
                observed_at=T0 + timedelta(seconds=50),
                close=1.01,
                interval=10,
            ),
        ],
        config,
        T0 + timedelta(seconds=100),
        window_start=T0 - timedelta(seconds=100),
        closed_trades=[],
    )
    assert mismatched_period["comparison"]["comparable"] is True
    period_report = _report(
        config,
        closed_trades=_winning_trades(),
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i for i in range(1, 51)],
        baseline_override=mismatched_period,
    )
    assert period_report["baseline"]["comparison"]["comparable"] is False
    assert period_report["baseline"]["comparison"]["period_matches_report_window"] is False
    assert "BASELINE_PERIOD_DOES_NOT_MATCH_EVALUATION_WINDOW" in period_report["baseline"]["comparison"]["reasons"]
    assert period_report["viability"]["baseline_comparable"] is False
    assert period_report["viability"]["status"] == "positive_paper_evidence_but_baseline_not_comparable"
    assert period_report["viability"]["baseline_comparison"]["excess_return_measured"] is False
    assert period_report["viability"]["baseline_comparison"]["excess_return_pct_points"] is None

    # Pool-set mismatch: one discovered pool has no baseline data.
    pool_report = _report(
        config,
        discoveries=[_discovery("pool1"), _discovery("pool2")],
        closed_trades=_winning_trades(),
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i for i in range(1, 51)],
        candles=[
            _candle(
                "pool1",
                candle_at=T0,
                observed_at=T0 + timedelta(seconds=10),
                close=1.0,
                interval=10,
            ),
            _candle(
                "pool1",
                candle_at=T0 + timedelta(seconds=40),
                observed_at=T0 + timedelta(seconds=50),
                close=1.01,
                interval=10,
            ),
        ],
    )
    pool_comparison = pool_report["baseline"]["comparison"]
    assert pool_report["baseline"]["available"] is True
    assert pool_comparison["comparable"] is False
    assert pool_comparison["eligible_pool_ids"] == ["solana:pool1", "solana:pool2"]
    assert pool_comparison["included_pool_ids"] == ["solana:pool1"]
    assert pool_comparison["excluded_pool_ids"] == ["solana:pool2"]
    assert pool_comparison["pool_set_matches"] is False
    assert "MISSING_OR_INCOMPLETE_BASELINE_DATA_FOR_POOLS" in pool_comparison["reasons"]
    assert pool_report["viability"]["baseline_comparable"] is False
    assert pool_report["viability"]["status"] == "positive_paper_evidence_but_baseline_not_comparable"
    assert pool_report["viability"]["baseline_comparison"]["excess_return_measured"] is False


def test_pre_first_seen_prices_and_trades_never_affect_aligned_comparison(config):
    first_seen = T0 + timedelta(seconds=300)
    discovery = _discovery("pool1", first_seen=first_seen)
    candles = [
        # Starts before first_seen_at: must never be used as the baseline opening mark.
        _candle(
            "pool1",
            candle_at=T0,
            observed_at=first_seen,
            close=100.0,
            interval=300,
        ),
        _candle(
            "pool1",
            candle_at=first_seen,
            observed_at=first_seen + timedelta(seconds=300),
            close=1.0,
            interval=300,
        ),
        _candle(
            "pool1",
            candle_at=first_seen + timedelta(seconds=300),
            observed_at=first_seen + timedelta(seconds=600),
            close=1.2,
            interval=300,
        ),
    ]
    trades = [
        # Opened before the pool was discovered: excluded from the strategy side too.
        {
            "id": 1,
            "chain": "solana",
            "pair_address": "pool1",
            "opened_at": to_iso(T0),
            "closed_at": to_iso(T0 + timedelta(seconds=100)),
            "realized_pnl_usd": 1000.0,
            "entry_notional_usd": 1.0,
        },
        {
            "id": 2,
            "chain": "solana",
            "pair_address": "pool1",
            "opened_at": to_iso(first_seen),
            "closed_at": to_iso(first_seen + timedelta(seconds=300)),
            "realized_pnl_usd": 3.0,
            "entry_notional_usd": 10.0,
        },
    ]
    as_of = first_seen + timedelta(seconds=900)
    baseline = baseline_report(
        [discovery],
        candles,
        config,
        as_of,
        window_start=T0,
        closed_trades=trades,
    )
    assert baseline["available"] is True
    assert baseline["comparison"]["comparable"] is True
    assert baseline["comparison"]["pool_eligible_windows"]["solana:pool1"]["start"] == to_iso(first_seen)
    entry = baseline["pools"][0]
    assert entry["eligible_start"] == to_iso(first_seen)
    assert entry["eligible_end"] == to_iso(as_of)
    assert entry["pre_eligible_candles_excluded"] == 1
    assert entry["opening_candle_at"] == to_iso(first_seen)
    assert entry["gross_return_pct"] == pytest.approx(20.0)
    assert entry["strategy_closed_trade_count"] == 1
    assert entry["strategy_net_return_pct"] == pytest.approx(30.0)
    exclusions = baseline["comparison"]["strategy_trade_exclusions"]["trades_outside_eligible_window"]
    assert [item["trade_id"] for item in exclusions] == [1]
    assert exclusions[0]["eligible_start"] == to_iso(first_seen)

    # The full report uses the pre-discovery trade to set the configured start,
    # but neither side of the comparison may use any pre-first-seen price.
    report = _report(
        config,
        discoveries=[discovery],
        candles=candles,
        closed_trades=trades,
        generated_at=as_of,
        equity_curve=[30.0, 31.0, 33.0],
    )
    assert report["window"]["start"] == to_iso(T0)
    assert report["baseline"]["comparison"]["comparable"] is True
    assert report["baseline"]["pools"][0]["eligible_start"] == to_iso(first_seen)
    assert report["baseline"]["pools"][0]["gross_return_pct"] == pytest.approx(20.0)
    assert report["baseline"]["pools"][0]["strategy_net_return_pct"] == pytest.approx(30.0)
    assert report["baseline"]["comparison"]["strategy_equal_weight_net_return_pct"] == pytest.approx(30.0)
    assert report["viability"]["baseline_comparison"]["excess_return_pct_points"] == pytest.approx(
        30.0 - report["baseline"]["equal_weight_net_return_pct"]
    )


def test_eligible_window_boundary_at_first_seen_at_is_exact(config):
    first_seen = T0 + timedelta(seconds=300)
    discovery = _discovery("pool1", first_seen=first_seen)
    candles = [
        # Candle starts 1s before first_seen: excluded even though observed at first_seen.
        _candle(
            "pool1",
            candle_at=first_seen - timedelta(seconds=1),
            observed_at=first_seen,
            close=50.0,
            interval=10,
        ),
        # Candle starts at first_seen but was observed before availability: excluded.
        _candle(
            "pool1",
            candle_at=first_seen,
            observed_at=first_seen - timedelta(seconds=1),
            close=60.0,
            interval=10,
        ),
        # Exact boundary (candle start and observation both at first_seen): included.
        _candle(
            "pool1",
            candle_at=first_seen,
            observed_at=first_seen,
            close=1.0,
            interval=10,
        ),
        _candle(
            "pool1",
            candle_at=first_seen + timedelta(seconds=10),
            observed_at=first_seen + timedelta(seconds=20),
            close=1.2,
            interval=10,
        ),
    ]
    trades = [
        {
            "id": 1,
            "chain": "solana",
            "pair_address": "pool1",
            "opened_at": to_iso(first_seen - timedelta(seconds=1)),
            "closed_at": to_iso(first_seen + timedelta(seconds=5)),
            "realized_pnl_usd": 500.0,
            "entry_notional_usd": 1.0,
        },
        {
            "id": 2,
            "chain": "solana",
            "pair_address": "pool1",
            "opened_at": to_iso(first_seen),
            "closed_at": to_iso(first_seen + timedelta(seconds=5)),
            "realized_pnl_usd": 3.0,
            "entry_notional_usd": 10.0,
        },
    ]
    baseline = baseline_report(
        [discovery],
        candles,
        config,
        first_seen + timedelta(seconds=60),
        window_start=T0,
        closed_trades=trades,
    )
    assert baseline["comparison"]["comparable"] is True
    entry = baseline["pools"][0]
    assert entry["eligible_start"] == to_iso(first_seen)
    assert entry["opening_candle_at"] == to_iso(first_seen)
    assert entry["pre_eligible_candles_excluded"] == 2
    assert entry["gross_return_pct"] == pytest.approx(20.0)
    assert entry["strategy_closed_trade_count"] == 1
    assert entry["strategy_net_return_pct"] == pytest.approx(30.0)


def test_missing_or_invalid_first_seen_blocks_excess_return_claim(config):
    missing = _discovery("pool2")
    missing["first_seen_at"] = None
    invalid = _discovery("pool3")
    invalid["first_seen_at"] = "not-a-timestamp"
    future = _discovery("pool4", first_seen=T0 + timedelta(seconds=500))
    discoveries = [_discovery("pool1"), missing, invalid, future]
    candles = [
        _candle("pool1", candle_at=T0, observed_at=T0 + timedelta(seconds=10), close=1.0, interval=10),
        _candle("pool1", candle_at=T0 + timedelta(seconds=40), observed_at=T0 + timedelta(seconds=50), close=1.01, interval=10),
        # Valid candles for excluded pools must not sneak into per_pool baselines.
        _candle("pool2", candle_at=T0, observed_at=T0 + timedelta(seconds=10), close=5.0, interval=10),
        _candle("pool2", candle_at=T0 + timedelta(seconds=40), observed_at=T0 + timedelta(seconds=50), close=10.0, interval=10),
        _candle("pool3", candle_at=T0, observed_at=T0 + timedelta(seconds=10), close=5.0, interval=10),
        _candle("pool3", candle_at=T0 + timedelta(seconds=40), observed_at=T0 + timedelta(seconds=50), close=10.0, interval=10),
    ]
    report = _report(
        config,
        discoveries=discoveries,
        candles=candles,
        closed_trades=_winning_trades(),
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i for i in range(1, 51)],
    )
    baseline = report["baseline"]
    comparison = baseline["comparison"]
    assert baseline["available"] is True
    assert comparison["comparable"] is False
    assert comparison["status"] == "NOT_COMPARABLE"
    assert comparison["eligible_pool_ids"] == [
        "solana:pool1",
        "solana:pool2",
        "solana:pool3",
        "solana:pool4",
    ]
    assert comparison["included_pool_ids"] == ["solana:pool1"]
    assert comparison["excluded_pool_ids"] == [
        "solana:pool2",
        "solana:pool3",
        "solana:pool4",
    ]
    assert comparison["eligible_pool_count"] == 4
    assert comparison["aligned_cohort_pool_count"] == 1
    skipped_by_pool = {item["pool_id"]: item["reason"] for item in baseline["skipped_pools"]}
    assert skipped_by_pool["solana:pool2"] == "MISSING_OR_INVALID_FIRST_SEEN_AT"
    assert skipped_by_pool["solana:pool3"] == "MISSING_OR_INVALID_FIRST_SEEN_AT"
    assert skipped_by_pool["solana:pool4"] == "FIRST_SEEN_AFTER_EVALUATION_END"
    assert set(comparison["pool_eligible_windows"]) == {"solana:pool1"}
    assert "INCOMPLETE_ELIGIBLE_POOL_COHORT" in comparison["reasons"]
    assert [pool["pool_address"] for pool in baseline["pools"]] == ["pool1"]
    assert report["viability"]["baseline_comparable"] is False
    assert report["viability"]["status"] == "positive_paper_evidence_but_baseline_not_comparable"
    assert report["viability"]["baseline_comparison"]["excess_return_measured"] is False
    assert report["viability"]["baseline_comparison"]["excess_return_pct_points"] is None


def test_asymmetric_strategy_cohort_or_unassignable_trades_block_excess_claim(config):
    candles = [
        _candle("pool1", candle_at=T0, observed_at=T0 + timedelta(seconds=10), close=1.0, interval=10),
        _candle("pool1", candle_at=T0 + timedelta(seconds=40), observed_at=T0 + timedelta(seconds=50), close=1.01, interval=10),
    ]
    outside_cohort = {
        "id": 999,
        "chain": "solana",
        "pair_address": "pool2",
        "opened_at": to_iso(T0),
        "closed_at": to_iso(T0 + timedelta(seconds=1)),
        "realized_pnl_usd": 100.0,
        "entry_notional_usd": 10.0,
    }
    report = _report(
        config,
        candles=candles,
        closed_trades=_winning_trades() + [outside_cohort],
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i for i in range(1, 51)],
    )
    comparison = report["baseline"]["comparison"]
    assert comparison["pool_set_matches"] is True
    assert comparison["comparable"] is False
    assert "STRATEGY_TRADES_OUTSIDE_ELIGIBLE_COHORT" in comparison["reasons"]
    assert comparison["strategy_trade_exclusions"]["trades_outside_cohort"][0]["trade_id"] == 999
    assert report["viability"]["baseline_comparable"] is False
    assert report["viability"]["status"] == "positive_paper_evidence_but_baseline_not_comparable"
    assert report["viability"]["baseline_comparison"]["excess_return_measured"] is False

    unassignable = {
        "id": 1000,
        "chain": None,
        "pair_address": "pool1",
        "opened_at": to_iso(T0),
        "closed_at": to_iso(T0 + timedelta(seconds=1)),
        "realized_pnl_usd": 1.0,
        "entry_notional_usd": 10.0,
    }
    report2 = _report(
        config,
        candles=candles,
        closed_trades=_winning_trades() + [unassignable],
        generated_at=T0 + timedelta(seconds=100),
        equity_curve=[30.0] + [30.0 + i for i in range(1, 51)],
    )
    comparison2 = report2["baseline"]["comparison"]
    assert comparison2["comparable"] is False
    assert "STRATEGY_TRADE_DATA_UNALIGNABLE" in comparison2["reasons"]
    assert comparison2["strategy_trade_exclusions"]["invalid_or_unassignable_trades"][0]["trade_id"] == 1000
    assert report2["viability"]["baseline_comparable"] is False
    assert report2["viability"]["status"] == "positive_paper_evidence_but_baseline_not_comparable"
    assert report2["viability"]["baseline_comparison"]["excess_return_measured"] is False
