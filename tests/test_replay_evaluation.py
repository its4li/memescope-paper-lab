from __future__ import annotations

import hashlib
from datetime import timedelta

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
    # Only the OHLCV close mark is observed at the bucket-close decision time.
    assert first.snapshot.fields["price_usd"].observed_at == T0
    assert second.snapshot.fields["price_usd"].observed_at == T0 + timedelta(seconds=300)
    assert second.snapshot.fields["price_usd"].value == 1.2
    assert "not a guaranteed executable price" in second.snapshot.fields["price_usd"].note
    assert second.snapshot.raw["replay"]["ohlcv_is_discovery_evidence"] is False
    assert second.snapshot.raw["replay"]["price_is_execution_guarantee"] is False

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
    baseline = baseline_report(discoveries, candles, config, as_of)
    assert baseline["available"] is True
    assert baseline["execution_quality"] == "close_mark_not_executable"
    assert baseline["pool_count"] == 2
    assert baseline["synthetic"] is True
    pools = {pool["pool_address"]: pool for pool in baseline["pools"]}
    cost = (2 * 100.0 + 2 * 75.0) / 10000.0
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
    # 50 wins spread across the window: train 30, validation 10, test 10, no baseline available.
    assert large["viability"]["closed_trade_count"] == 50
    assert large["viability"]["status"] == "positive_paper_evidence_but_not_proof"
    assert large["viability"]["is_proof_of_profitability"] is False
    assert "POSITIVE_TEST_SEGMENT" in large["viability"]["reasons"]
    assert any("not proof" in caveat.lower() for caveat in large["viability"]["caveats"])
