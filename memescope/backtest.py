from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any

from memescope.config import Config
from memescope.db import Database
from memescope.metrics import compute_metrics
from memescope.models import (
    HistoricalBar,
    RiskDecision,
    TokenSnapshot,
    ensure_utc,
    to_iso,
)
from memescope.paper import PaperEngine, dec, money
from memescope.risk import RiskEngine

BACKTEST_ASSUMPTIONS = [
    "Strict timestamp order: decisions use only that bar's close; entries/exits use the next bar's open or a later intrabar level.",
    "No future candles, holder counts, or later metadata are used to decide an earlier trade.",
    "The synthetic history is not genuine market history and cannot support claims about real performance.",
    "Survivorship and coverage limits: only the three deterministic fixture tokens are present; delisted or ungenerated pairs are absent.",
    "Stop-loss fills use the stop level unless the bar opens beyond it, in which case the open is used; real gaps and thin liquidity can be worse.",
    "Only one paper position may be open; a 30-minute cooldown (demo config) applies after each exit.",
]


class BacktestEngine:
    """Isolated historical simulator. It never touches the forward portfolio tables."""

    def __init__(self, config: Config):
        self.config = config.model_copy(deep=True)
        self.config.app.environment = "test"
        self.config.paper.starting_balance_usd = float(config.backtest.initial_balance_usd)
        self.config.paper.buy_failure_probability = 0.0
        self.config.paper.sell_failure_probability = 0.0
        self.risk = RiskEngine(self.config)

    def run(self, bars: list[HistoricalBar]) -> dict[str, Any]:
        if not bars:
            raise ValueError("Backtest requires at least one timestamped bar")
        for bar in bars:
            if not bar.synthetic:
                raise ValueError("Backtest only supports clearly labelled synthetic history in this MVP")

        counts: dict[str, int] = defaultdict(int)
        seen_keys: set[tuple[datetime, str]] = set()
        ordered = sorted(bars, key=lambda item: (ensure_utc(item.timestamp), item.pair_address, item.token_address))
        for bar in ordered:
            key = (ensure_utc(bar.timestamp), bar.pair_key)
            if key in seen_keys:
                raise ValueError("Duplicate timestamp for the same pair")
            seen_keys.add(key)
            counts[bar.pair_key] += 1
            if counts[bar.pair_key] > self.config.backtest.max_bars_per_token:
                raise ValueError("Backtest token bars exceed configured maximum")

        timestamps = [ensure_utc(bar.timestamp) for bar in ordered]
        opening_time = min(timestamps) - timedelta(seconds=1)
        db = Database(":memory:")
        account = PaperEngine(db, self.config)
        account.ensure_portfolio(opening_time)

        prior_decisions: dict[str, RiskDecision] = {}
        pending_entries: list[RiskDecision] = []
        last_bar_by_pair: dict[str, HistoricalBar] = {}
        decision_log: list[dict[str, Any]] = []

        for timestamp, group_iter in groupby(ordered, key=lambda item: ensure_utc(item.timestamp)):
            group = list(group_iter)
            by_pair = {bar.pair_key: bar for bar in group}
            for bar in group:
                last_bar_by_pair[bar.pair_key] = bar

            # 1) At the open, act only on the immediately preceding bar's risk decision.
            opened = account.get_open_position()
            if opened:
                position = opened["position"]
                pair_key = f"{position['chain']}:{position['pair_address']}"
                bar = by_pair.get(pair_key)
                if bar is not None:
                    prior = prior_decisions.get(pair_key)
                    if prior is None or prior.label != "PAPER_BUY_CANDIDATE":
                        reason = "RISK_DETERIORATION" if prior is not None else "RISK_DATA_UNAVAILABLE"
                        account.close_position(
                            now=timestamp,
                            exit_reason=reason,
                            snapshot=self._execution_snapshot(bar, timestamp, bar.open),
                        )
                    else:
                        stop = dec(position["stop_loss_price_usd"])
                        take_profit = position.get("take_profit_price_usd")
                        open_dec = dec(bar.open)
                        if open_dec <= stop:
                            account.close_position(
                                now=timestamp,
                                exit_reason="STOP_LOSS_GAP",
                                snapshot=self._execution_snapshot(bar, timestamp, bar.open),
                            )
                        elif dec(bar.low) <= stop:
                            account.close_position(
                                now=timestamp,
                                exit_reason="STOP_LOSS",
                                snapshot=self._execution_snapshot(bar, timestamp, stop),
                            )
                        elif take_profit is not None and dec(bar.high) >= dec(take_profit):
                            target = max(open_dec, dec(take_profit))
                            account.close_position(
                                now=timestamp,
                                exit_reason="TAKE_PROFIT",
                                snapshot=self._execution_snapshot(bar, timestamp, target),
                            )

            # 2) Flat at the open: consider signals from the previous timestamp only.
            entered_trade_id: int | None = None
            if account.get_open_position() is None and pending_entries:
                candidates: list[tuple[RiskDecision, HistoricalBar]] = []
                for decision in pending_entries:
                    key = f"{decision.chain}:{decision.pair_address}"
                    bar = by_pair.get(key)
                    if bar is not None and decision.label == "PAPER_BUY_CANDIDATE":
                        candidates.append((decision, bar))
                candidates.sort(key=lambda item: (-item[0].score, item[0].pair_address))
                portfolio = account.get_portfolio()
                if portfolio is not None:
                    cash = money(portfolio["cash_balance_usd"])
                    size = money(cash * dec(self.config.paper.max_position_pct_of_cash) / dec("100"))
                    for decision, bar in candidates:
                        result = account.execute_buy(
                            snapshot=self._execution_snapshot(bar, timestamp, bar.open),
                            now=timestamp,
                            requested_notional_usd=float(size),
                            reason=f"BACKTEST_ENTRY_PRIOR_CLOSE_SCORE_{decision.score:.2f}",
                        )
                        if result.ok:
                            entered_trade_id = result.trade_id
                            break
                        if result.reason in {
                            "COOLDOWN_ACTIVE", "INSUFFICIENT_PAPER_CASH",
                            "MAX_OPEN_POSITIONS_REACHED", "LEDGER_RECONCILIATION_FAILED",
                        }:
                            break

            # 3) If an entry occurred at this open, evaluate same-bar stop/take-profit after entry.
            opened = account.get_open_position()
            if opened and entered_trade_id is not None and opened["position"]["trade_id"] == entered_trade_id:
                position = opened["position"]
                pair_key = f"{position['chain']}:{position['pair_address']}"
                bar = by_pair.get(pair_key)
                if bar is not None:
                    stop = dec(position["stop_loss_price_usd"])
                    if dec(bar.open) <= stop:
                        account.close_position(
                            now=timestamp,
                            exit_reason="STOP_LOSS_GAP",
                            snapshot=self._execution_snapshot(bar, timestamp, bar.open),
                        )
                    elif dec(bar.low) <= stop:
                        account.close_position(
                            now=timestamp,
                            exit_reason="STOP_LOSS",
                            snapshot=self._execution_snapshot(bar, timestamp, stop),
                        )
                    else:
                        target = position.get("take_profit_price_usd")
                        if target is not None and dec(bar.high) >= dec(target):
                            account.close_position(
                                now=timestamp,
                                exit_reason="TAKE_PROFIT",
                                snapshot=self._execution_snapshot(bar, timestamp, max(dec(bar.open), dec(target))),
                            )

            # 4) Close-of-bar assessment is stored for the next timestamp only.
            current_decisions: dict[str, RiskDecision] = {}
            for bar in group:
                decision = self.risk.assess(bar.snapshot, timestamp)
                current_decisions[bar.pair_key] = decision
                decision_log.append(
                    {
                        "timestamp": to_iso(timestamp),
                        "symbol": bar.symbol,
                        "pair_address": bar.pair_address,
                        "score": decision.score,
                        "label": decision.label,
                        "reasons": decision.reasons,
                        "synthetic": True,
                    }
                )
            pending_entries = [
                decision for decision in current_decisions.values()
                if decision.label == "PAPER_BUY_CANDIDATE"
            ]
            prior_decisions = current_decisions

        # 5) Liquidate any open paper position at the final observed close (no future data).
        opened = account.get_open_position()
        if opened:
            position = opened["position"]
            pair_key = f"{position['chain']}:{position['pair_address']}"
            last_bar = last_bar_by_pair[pair_key]
            account.close_position(
                now=last_bar.timestamp,
                exit_reason="END_OF_DATA",
                snapshot=self._execution_snapshot(last_bar, last_bar.timestamp, last_bar.close),
            )

        reconciliation = account.reconcile()
        journal = account.journal(limit=1000)
        closed_trades = sorted(
            [trade for trade in journal["trades"] if trade["status"] == "CLOSED"],
            key=lambda trade: (trade["closed_at"] or "", trade["id"]),
        )
        metrics = compute_metrics(
            closed_trades,
            starting_balance_usd=self.config.paper.starting_balance_usd,
            label="SYNTHETIC_HISTORICAL_BACKTEST",
        )
        coverage = {
            "bar_count": len(ordered),
            "token_count": len(counts),
            "first_bar_at": to_iso(min(timestamps)),
            "last_bar_at": to_iso(max(timestamps)),
            "source": "synthetic_history",
            "synthetic": True,
            "survivorship_limit": "Only deterministic fixture tokens are included; no inference about omitted tokens.",
        }
        return {
            "started_at": to_iso(opening_time),
            "finished_at": to_iso(max(timestamps)),
            "mode": "SYNTHETIC_HISTORICAL_BACKTEST",
            "data_source": "synthetic_history",
            "synthetic": True,
            "reconciled": bool(reconciliation["ok"]),
            "reconciliation": reconciliation,
            "metrics": metrics,
            "trades": closed_trades,
            "orders": journal["orders"],
            "ledger": journal["ledger"],
            "decisions": decision_log,
            "coverage": coverage,
            "assumptions": BACKTEST_ASSUMPTIONS,
            "note": (
                "SYNTHETIC BACKTEST ONLY. Not genuine history, not a forecast, and not evidence of real profitability."
            ),
            "params": {
                "starting_balance_usd": self.config.paper.starting_balance_usd,
                "max_open_positions": self.config.paper.max_open_positions,
                "min_score": self.config.paper.min_score,
                "stop_loss_pct": self.config.paper.stop_loss_pct,
                "take_profit_pct": self.config.paper.take_profit_pct,
                "taker_fee_bps": self.config.paper.taker_fee_bps,
                "slippage_bps": self.config.paper.slippage_bps,
                "cooldown_seconds": self.config.paper.cooldown_seconds,
            },
        }

    @staticmethod
    def _execution_snapshot(bar: HistoricalBar, timestamp: datetime, execution_price: object) -> TokenSnapshot:
        """Snapshot known at execution time; only quote/liquidity are used by the broker."""

        snapshot = bar.snapshot.model_copy(deep=True)
        snapshot.observed_at = ensure_utc(timestamp)
        snapshot.fetched_at = ensure_utc(timestamp)
        for field in snapshot.fields.values():
            field.observed_at = ensure_utc(timestamp)
        price_field = snapshot.fields["price_usd"].model_copy(deep=True)
        price_field.value = float(execution_price)
        price_field.observed_at = ensure_utc(timestamp)
        price_field.verified = True
        snapshot.fields["price_usd"] = price_field
        liquidity_field = snapshot.fields["liquidity_usd"].model_copy(deep=True)
        liquidity_field.observed_at = ensure_utc(timestamp)
        snapshot.fields["liquidity_usd"] = liquidity_field
        return snapshot
