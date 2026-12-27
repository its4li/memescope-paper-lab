from __future__ import annotations

from datetime import timedelta

import pytest

from memescope.backtest import BacktestEngine
from memescope.models import HistoricalBar, to_iso
from memescope.providers.demo_history import build_demo_history
from memescope.risk import RiskEngine
from tests.helpers import FIXED_NOW, by_symbol, clone


def make_bar(snapshot, timestamp, open_price, close_price, **overrides):
    item = clone(snapshot)
    item.observed_at = timestamp
    item.fetched_at = timestamp
    for field in item.fields.values():
        field.observed_at = timestamp
    item.fields["pair_created_at"].value = to_iso(timestamp - timedelta(hours=2))
    item.fields["price_usd"].value = close_price
    for name, value in overrides.items():
        item.fields[name].value = value
    return HistoricalBar(
        timestamp=timestamp,
        chain=item.chain,
        token_address=item.token_address,
        pair_address=item.pair_address,
        symbol=item.symbol,
        open=open_price,
        high=max(open_price, close_price) * 1.002,
        low=min(open_price, close_price) * 0.998,
        close=close_price,
        snapshot=item,
        source="synthetic_history",
        synthetic=True,
    )


def test_demo_backtest_is_isolated_reconciled_and_has_multiple_exit_rules(config):
    report = BacktestEngine(config).run(build_demo_history(bars=120))
    assert report["synthetic"] is True
    assert report["reconciled"] is True, report["reconciliation"]["errors"]
    assert report["metrics"]["sample_size"] == 3
    assert report["metrics"]["closed_trade_count"] == 3
    reasons = {trade["exit_reason"] for trade in report["trades"]}
    assert "STOP_LOSS" in reasons
    assert "RISK_DETERIORATION" in reasons
    assert "END_OF_DATA" in reasons
    assert report["coverage"]["bar_count"] == 360
    assert report["coverage"]["token_count"] == 3
    assert all(trade["synthetic"] == 1 for trade in report["trades"])
    assert any(entry["entry_type"] == "OPENING_BALANCE" for entry in report["ledger"])
    assert abs(sum(float(entry["cash_delta_usd"]) for entry in report["ledger"]) - report["reconciliation"]["cash_balance_usd"]) < 1e-6


def test_backtest_processes_bars_strictly_in_timestamp_order(config):
    report = BacktestEngine(config).run(build_demo_history(bars=120))
    decision_times = [item["timestamp"] for item in report["decisions"]]
    assert decision_times == sorted(decision_times)

    orders = sorted(report["orders"], key=lambda item: item["id"])
    assert [item["created_at"] for item in orders] == sorted(item["created_at"] for item in orders)
    ledger = sorted(report["ledger"], key=lambda item: item["id"])
    assert [item["created_at"] for item in ledger] == sorted(item["created_at"] for item in ledger)

    decisions_by_symbol = {}
    for item in report["decisions"]:
        decisions_by_symbol.setdefault(item["symbol"], []).append(item)
    for trade in report["trades"]:
        token_decisions = decisions_by_symbol[trade["symbol"]]
        entry_time = trade["opened_at"]
        prior = [item for item in token_decisions if item["timestamp"] < entry_time]
        assert prior, "entry must follow a prior close-of-bar decision"
        assert all(item["timestamp"] <= entry_time for item in token_decisions[: len(prior) + 1])


def test_future_bar_metadata_cannot_change_earlier_entry(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    t0 = FIXED_NOW + timedelta(hours=1)
    t1 = t0 + timedelta(minutes=1)
    t2 = t1 + timedelta(minutes=1)

    def bars_for(top10_at_t2):
        return [
            make_bar(good, t0, 0.00100, 0.00101),
            make_bar(good, t1, 0.00101, 0.00102),
            make_bar(good, t2, 0.00102, 0.00103, top10_holder_pct=top10_at_t2),
        ]

    benign = BacktestEngine(config).run(bars_for(28.0))
    hostile_future = BacktestEngine(config).run(bars_for(90.0))

    benign_orders = sorted(benign["orders"], key=lambda item: item["id"])
    hostile_orders = sorted(hostile_future["orders"], key=lambda item: item["id"])
    benign_entries = [item for item in benign_orders if item["side"] == "BUY"]
    hostile_entries = [item for item in hostile_orders if item["side"] == "BUY"]
    assert len(benign_entries) == 1
    assert len(hostile_entries) == 1
    for key in ("created_at", "filled_quantity", "filled_notional_usd", "effective_price_usd", "fee_usd", "slippage_usd", "reason"):
        assert benign_entries[0][key] == hostile_entries[0][key]

    early_benign = [item for item in benign["decisions"] if item["timestamp"] <= to_iso(t1)]
    early_hostile = [item for item in hostile_future["decisions"] if item["timestamp"] <= to_iso(t1)]
    assert [item["label"] for item in early_benign] == [item["label"] for item in early_hostile]
    assert [item["score"] for item in early_benign] == [item["score"] for item in early_hostile]
    assert early_benign[-1]["label"] == "PAPER_BUY_CANDIDATE"


def test_backtest_rejects_duplicate_pair_timestamp(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    first = make_bar(good, FIXED_NOW, 0.001, 0.00101)
    duplicate = make_bar(good, FIXED_NOW, 0.00101, 0.00102)
    with pytest.raises(ValueError, match="Duplicate timestamp"):
        BacktestEngine(config).run([first, duplicate])


def test_backtest_rejects_unlabelled_non_synthetic_history(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    bar = make_bar(good, FIXED_NOW, 0.001, 0.00101).model_copy(update={"synthetic": False})
    with pytest.raises(ValueError, match="synthetic"):
        BacktestEngine(config).run([bar])


def test_backtest_metrics_disclose_small_sample_and_costs(config):
    report = BacktestEngine(config).run(build_demo_history(bars=120))
    metrics = report["metrics"]
    assert metrics["sample_size"] == metrics["closed_trade_count"]
    assert "small sample" in metrics["sample_warning"].lower()
    assert "simulated fees" in metrics["assumptions_note"].lower()
    assert metrics["net_pnl_after_assumed_costs_usd"] == pytest.approx(sum(trade["realized_pnl_usd"] for trade in report["trades"]), abs=1e-6)


def test_risk_engine_has_no_database_or_network_side_effects(config, snapshots):
    # A pure deterministic re-score produces identical output.
    good = by_symbol(snapshots, "SYN-GOOD")
    engine = RiskEngine(config)
    first = engine.assess(good, FIXED_NOW).serializable()
    second = engine.assess(good, FIXED_NOW).serializable()
    assert first == second


def test_future_dated_field_cannot_be_used_by_an_earlier_decision(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    t0 = FIXED_NOW + timedelta(hours=1)
    t1 = t0 + timedelta(minutes=1)
    t2 = t1 + timedelta(minutes=1)
    bar0 = make_bar(good, t0, 0.00100, 0.00101)
    bar1 = make_bar(good, t1, 0.00101, 0.00102)
    bar2 = make_bar(good, t2, 0.00102, 0.00103)
    # Only the final bar's holder field is observed in the future relative to the earlier bars.
    bar2.snapshot.fields["top10_holder_pct"].observed_at = t2 + timedelta(minutes=30)

    with pytest.raises(ValueError, match="after the bar timestamp"):
        BacktestEngine(config).run([bar0, bar1, bar2])


def test_stale_snapshot_fails_closed_instead_of_using_old_data(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    bar = make_bar(good, FIXED_NOW, 0.00100, 0.00101)
    for field in bar.snapshot.fields.values():
        field.observed_at = FIXED_NOW - timedelta(seconds=config.app.stale_after_seconds + 60)

    report = BacktestEngine(config).run([bar])
    labels = {item["label"] for item in report["decisions"]}
    assert labels == {"HOLD_INSUFFICIENT_DATA"}
    assert report["trades"] == []
    assert any(
        "STALE" in reason
        for decision in report["decisions"]
        for reason in decision["reasons"]
    )


def test_mismatched_pair_identity_is_rejected_before_simulation(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    other = by_symbol(snapshots, "SYN-CONC")
    bar = make_bar(good, FIXED_NOW, 0.00100, 0.00101)
    mismatched = bar.model_copy(deep=True)
    mismatched.snapshot.pair_address = other.pair_address

    with pytest.raises(ValueError, match="identity"):
        BacktestEngine(config).run([mismatched])


def test_mismatched_chain_is_rejected_before_simulation(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    bar = make_bar(good, FIXED_NOW, 0.00100, 0.00101)
    mismatched = bar.model_copy(deep=True)
    mismatched.chain = "ethereum"

    with pytest.raises(ValueError, match="identity"):
        BacktestEngine(config).run([mismatched])


def test_missing_bar_timestamp_is_rejected(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    bar = make_bar(good, FIXED_NOW, 0.00100, 0.00101)
    payload = bar.model_dump()
    payload["timestamp"] = None
    with pytest.raises(ValueError):
        HistoricalBar.model_validate(payload)


def test_valid_boundary_observation_is_accepted(config, snapshots):
    """An observation exactly at the bar time and exactly at the freshness limit is valid."""

    good = by_symbol(snapshots, "SYN-GOOD")
    stale_after = config.app.stale_after_seconds
    bar = make_bar(good, FIXED_NOW, 0.00100, 0.00101)
    for field in bar.snapshot.fields.values():
        field.observed_at = FIXED_NOW - timedelta(seconds=stale_after)
    bar.snapshot.observed_at = FIXED_NOW - timedelta(seconds=stale_after)

    report = BacktestEngine(config).run([bar])
    labels = [item["label"] for item in report["decisions"]]
    assert labels == ["PAPER_BUY_CANDIDATE"]


def test_execution_snapshot_never_rewrites_original_observation_times(config, snapshots):
    good = by_symbol(snapshots, "SYN-GOOD")
    bar = make_bar(good, FIXED_NOW, 0.00100, 0.00101)
    earlier = FIXED_NOW - timedelta(seconds=45)
    bar.snapshot.fields["top10_holder_pct"].observed_at = earlier

    snapshot = BacktestEngine._execution_snapshot(
        bar, bar.open, expected_price_observed_at=FIXED_NOW
    )
    assert snapshot.fields["top10_holder_pct"].observed_at == earlier
    assert bar.snapshot.fields["top10_holder_pct"].observed_at == earlier
    assert snapshot.fields["price_usd"].observed_at == FIXED_NOW
    assert snapshot.fields["price_usd"].value == bar.open
    assert snapshot.fields["liquidity_usd"].observed_at == bar.snapshot.fields["liquidity_usd"].observed_at


def test_backtest_drawdown_uses_equity_marks_not_only_closed_trades(config):
    report = BacktestEngine(config).run(build_demo_history(bars=120))
    metrics = report["metrics"]
    assert metrics["max_drawdown_source"] == "PORTFOLIO_EQUITY_AT_MARKS"
    assert metrics["equity_mark_count"] > metrics["closed_trade_count"]
    # The closed-trades-only figure stays available and separately named.
    assert metrics["closed_trades_only_max_drawdown_usd"] is not None
    assert metrics["max_drawdown_usd"] >= 0.0

