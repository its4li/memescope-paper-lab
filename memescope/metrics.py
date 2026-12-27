from __future__ import annotations

from typing import Any


def compute_metrics(
    closed_trades: list[dict[str, Any]],
    *,
    starting_balance_usd: float,
    open_unrealized_pnl_usd: float | None = None,
    open_net_unrealized_pnl_usd: float | None = None,
    open_gross_unrealized_pnl_usd: float | None = None,
    equity_curve: list[float] | None = None,
    label: str = "PAPER_FORWARD",
) -> dict[str, Any]:
    """Descriptive paper metrics. Never a prediction or recommendation.

    Drawdown comes from a portfolio equity series when one is supplied (cash plus
    marked open positions, net of estimated exit costs); otherwise the fallback is
    the realized-only curve of closed trades, reported separately and labelled.
    """

    realized = [float(trade.get("realized_pnl_usd") or 0.0) for trade in closed_trades]
    count = len(realized)
    wins = [value for value in realized if value > 0]
    losses = [value for value in realized if value < 0]
    flat = [value for value in realized if value == 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    net_pnl = sum(realized)

    closed_equity = float(starting_balance_usd)
    closed_peak = closed_equity
    closed_dd_usd = 0.0
    closed_dd_pct = 0.0
    for value in realized:
        closed_equity += value
        closed_peak = max(closed_peak, closed_equity)
        drawdown = closed_peak - closed_equity
        drawdown_pct = (drawdown / closed_peak * 100) if closed_peak > 0 else 0.0
        closed_dd_usd = max(closed_dd_usd, drawdown)
        closed_dd_pct = max(closed_dd_pct, drawdown_pct)

    series = [float(value) for value in (equity_curve or []) if value is not None]
    if series:
        equity_peak = series[0]
        eq_dd_usd = 0.0
        eq_dd_pct = 0.0
        for value in series:
            equity_peak = max(equity_peak, value)
            drawdown = equity_peak - value
            drawdown_pct = (drawdown / equity_peak * 100) if equity_peak > 0 else 0.0
            eq_dd_usd = max(eq_dd_usd, drawdown)
            eq_dd_pct = max(eq_dd_pct, drawdown_pct)
        drawdown_source = "PORTFOLIO_EQUITY_AT_MARKS"
        max_drawdown_usd, max_drawdown_pct = eq_dd_usd, eq_dd_pct
        mark_count = len(series)
    else:
        drawdown_source = "CLOSED_TRADES_ONLY"
        max_drawdown_usd, max_drawdown_pct = closed_dd_usd, closed_dd_pct
        mark_count = 0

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
        "max_drawdown_source": drawdown_source,
        "equity_mark_count": mark_count,
        "closed_trades_only_max_drawdown_usd": round(closed_dd_usd, 8),
        "closed_trades_only_max_drawdown_pct": round(closed_dd_pct, 6),
        "open_unrealized_pnl_usd": open_unrealized_pnl_usd,
        "open_gross_unrealized_pnl_usd": open_gross_unrealized_pnl_usd,
        "open_net_unrealized_pnl_usd": open_net_unrealized_pnl_usd,
        "sample_warning": (
            "Small sample: descriptive only, not statistically reliable."
            if count < 30 else
            "Descriptive paper statistics only; synthetic or short samples do not predict returns."
        ),
        "assumptions_note": (
            "Net PnL includes simulated fees, slippage, and latency assumptions. "
            "Open-position net values deduct estimated exit fee and slippage from the same model. "
            "Metrics exclude taxes, priority fees, failed transaction costs, MEV, and market impact beyond the model."
        ),
    }
