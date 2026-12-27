from __future__ import annotations

from typing import Any


def compute_metrics(
    closed_trades: list[dict[str, Any]],
    *,
    starting_balance_usd: float,
    open_unrealized_pnl_usd: float | None = None,
    label: str = "PAPER_FORWARD",
) -> dict[str, Any]:
    """Descriptive paper metrics. Never a prediction or recommendation."""

    realized = [float(trade.get("realized_pnl_usd") or 0.0) for trade in closed_trades]
    count = len(realized)
    wins = [value for value in realized if value > 0]
    losses = [value for value in realized if value < 0]
    flat = [value for value in realized if value == 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    net_pnl = sum(realized)
    equity = float(starting_balance_usd)
    peak = equity
    max_drawdown_usd = 0.0
    max_drawdown_pct = 0.0
    for value in realized:
        equity += value
        peak = max(peak, equity)
        drawdown = peak - equity
        drawdown_pct = (drawdown / peak * 100) if peak > 0 else 0.0
        max_drawdown_usd = max(max_drawdown_usd, drawdown)
        max_drawdown_pct = max(max_drawdown_pct, drawdown_pct)

    profit_factor: float | None
    if gross_loss > 0:
        profit_factor = round(gross_profit / gross_loss, 4)
    else:
        profit_factor = None

    return {
        "label": label,
        "starting_balance_usd": round(float(starting_balance_usd), 8),
        "closed_trade_count": count,
        "sample_size": count,
        "win_count": len(wins),
        "loss_count": len(losses),
        "breakeven_count": len(flat),
        "win_rate": round(len(wins) / count, 6) if count else None,
        "net_pnl_after_assumed_costs_usd": round(net_pnl, 8),
        "net_return_on_starting_balance_pct": round(net_pnl / starting_balance_usd * 100, 6) if starting_balance_usd else None,
        "gross_profit_usd": round(gross_profit, 8),
        "gross_loss_usd": round(gross_loss, 8),
        "average_win_usd": round(gross_profit / len(wins), 8) if wins else None,
        "average_loss_usd": round(sum(losses) / len(losses), 8) if losses else None,
        "expectancy_per_closed_trade_usd": round(net_pnl / count, 8) if count else None,
        "profit_factor": profit_factor,
        "profit_factor_note": (
            "undefined_no_losses" if count and not losses and wins else
            "undefined_no_trades" if not count else "defined"
        ),
        "max_drawdown_usd": round(max_drawdown_usd, 8),
        "max_drawdown_pct": round(max_drawdown_pct, 6),
        "open_unrealized_pnl_usd": open_unrealized_pnl_usd,
        "sample_warning": (
            "Small sample: descriptive only, not statistically reliable."
            if count < 30 else
            "Descriptive paper statistics only; synthetic or short samples do not predict returns."
        ),
        "assumptions_note": (
            "Net PnL includes simulated fees, slippage, and latency assumptions. "
            "It excludes taxes, priority fees, failed transaction costs, MEV, and market impact beyond the model."
        ),
    }
