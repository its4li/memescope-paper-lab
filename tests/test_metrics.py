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


def test_equity_curve_drawdown_captures_open_position_decline_before_close():
    """A position that drops while open creates drawdown although no trade has closed yet."""

    metrics = compute_metrics(
        [],
        starting_balance_usd=30.0,
        equity_curve=[30.0, 30.0, 29.6, 28.9, 29.4, 30.2],
    )
    assert metrics["max_drawdown_source"] == "PORTFOLIO_EQUITY_AT_MARKS"
    assert metrics["equity_mark_count"] == 6
    assert metrics["max_drawdown_usd"] == pytest.approx(1.1)
    assert metrics["max_drawdown_pct"] == pytest.approx(1.1 / 30.0 * 100.0)
    # No closed trades: drawdown-by-closed-trades stays zero and is reported separately.
    assert metrics["closed_trades_only_max_drawdown_usd"] == 0.0
    assert metrics["closed_trade_count"] == 0


def test_closed_trade_drawdown_is_reported_separately_from_equity_drawdown():
    metrics = compute_metrics(
        [trade(-2.0), trade(1.0)],
        starting_balance_usd=30.0,
        equity_curve=[30.0, 28.0, 29.0],
    )
    assert metrics["max_drawdown_source"] == "PORTFOLIO_EQUITY_AT_MARKS"
    assert metrics["max_drawdown_usd"] == pytest.approx(2.0)
    assert metrics["closed_trades_only_max_drawdown_usd"] == pytest.approx(2.0)


def test_empty_equity_series_falls_back_to_closed_trades_and_says_so():
    metrics = compute_metrics([trade(3.0), trade(-1.0), trade(-1.0)], starting_balance_usd=30.0)
    assert metrics["max_drawdown_source"] == "CLOSED_TRADES_ONLY"
    assert metrics["equity_mark_count"] == 0
    assert metrics["max_drawdown_usd"] == pytest.approx(2.0)
    assert metrics["closed_trades_only_max_drawdown_usd"] == pytest.approx(2.0)


def test_realized_pnl_is_not_double_counted_in_equity_drawdown():
    """The equity curve is cash-based, so adding realized PnL again would inflate the peak."""

    metrics = compute_metrics(
        [trade(1.0)],
        starting_balance_usd=30.0,
        equity_curve=[30.0, 31.0, 30.5],
    )
    assert metrics["max_drawdown_usd"] == pytest.approx(0.5)
    assert metrics["max_drawdown_pct"] == pytest.approx(0.5 / 31.0 * 100.0)

