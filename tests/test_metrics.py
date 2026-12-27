from __future__ import annotations

import pytest

from memescope.metrics import compute_metrics


def trade(pnl: float):
    return {"realized_pnl_usd": pnl}


def test_metrics_are_descriptive_and_include_sample_and_costs_note():
    metrics = compute_metrics(
        [trade(3.0), trade(-1.0), trade(-1.0), trade(0.0)],
        starting_balance_usd=30.0,
        label="PAPER_FORWARD",
    )
    assert metrics["closed_trade_count"] == 4
    assert metrics["sample_size"] == 4
    assert metrics["win_rate"] == pytest.approx(0.25)
    assert metrics["net_pnl_after_assumed_costs_usd"] == pytest.approx(1.0)
    assert metrics["gross_profit_usd"] == pytest.approx(3.0)
    assert metrics["gross_loss_usd"] == pytest.approx(2.0)
    assert metrics["average_win_usd"] == pytest.approx(3.0)
    assert metrics["average_loss_usd"] == pytest.approx(-1.0)
    assert metrics["expectancy_per_closed_trade_usd"] == pytest.approx(0.25)
    assert metrics["profit_factor"] == pytest.approx(1.5)
    assert metrics["profit_factor_note"] == "defined"
    assert metrics["max_drawdown_usd"] == pytest.approx(2.0)
    assert "small sample" in metrics["sample_warning"].lower()
    assert "not" in metrics["sample_warning"].lower()
    assert "simulated fees" in metrics["assumptions_note"].lower()
    # Worst-case drawdown timing: peak 33 after +3, then trough 31 after two losses.
    assert metrics["max_drawdown_pct"] == pytest.approx(2.0 / 33.0 * 100.0)


def test_no_trades_returns_unknown_ratios_not_fabricated_values():
    metrics = compute_metrics([], starting_balance_usd=30.0)
    assert metrics["sample_size"] == 0
    assert metrics["win_rate"] is None
    assert metrics["profit_factor"] is None
    assert metrics["profit_factor_note"] == "undefined_no_trades"
    assert metrics["expectancy_per_closed_trade_usd"] is None
    assert metrics["net_pnl_after_assumed_costs_usd"] == 0.0
    assert metrics["max_drawdown_pct"] == 0.0


def test_no_losses_profit_factor_is_undefined_not_infinite():
    metrics = compute_metrics([trade(1.0), trade(2.0)], starting_balance_usd=30.0)
    assert metrics["profit_factor"] is None
    assert metrics["profit_factor_note"] == "undefined_no_losses"
    assert metrics["win_rate"] == pytest.approx(1.0)
    assert metrics["net_pnl_after_assumed_costs_usd"] == pytest.approx(3.0)
