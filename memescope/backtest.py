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
    "Each bar snapshot must belong to the bar's chain, pair, and token, and its fields must not be observed after the bar timestamp.",
    "Every critical observation is re-checked at decision time: future-dated, stale, missing, or mismatched fields fail closed to HOLD/REJECT.",
    "Original field observation timestamps are preserved; execution never rewrites them to the decision time.",
    "The synthetic history is not genuine market history and cannot support claims about real performance.",
    "Survivorship and coverage limits: only the three deterministic fixture tokens are present; delisted or ungenerated pairs are absent.",
    "Stop-loss fills use the stop level unless the bar opens beyond it, in which case the open is used; real gaps and thin liquidity can be worse.",
    "Only one paper position may be open; a 30-minute cooldown (demo config) applies after each exit.",
]


BACKTEST_PROVIDER_ASSUMPTIONS = [
    "Provider-data replay admits a bar only when its OHLCV bucket is complete by the decision time and its original local observed_at is at or before that decision time; replay_as_of is only the execution cutoff.",
    "Candles with candle times but no local observed_at availability timestamp are retrospective-only and are excluded from point-in-time replay instead of inferring a received time.",
    "OHLCV candles are market marks, not guaranteed executable prices: entries/exits are modeled at the next bar's open or an intrabar stop/take-profit level with configured fees and slippage.",
    "OHLCV history does not prove the app discovered a pool in the past; first_seen_at comes only from locally stored discovery observations.",
    "OHLCV calls may skip intervals without swaps, so coverage can be incomplete and gaps are visible as missing bars.",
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
        self.stale_after = self.config.app.stale_after_seconds

    def run(self, bars: list[HistoricalBar], *, allow_provider_history: bool = False) -> dict[str, Any]:
        if not bars:
            raise ValueError("Backtest requires at least one timestamped bar")
        if not allow_provider_history:
            for bar in bars:
                if not bar.synthetic:
                    raise ValueError("Backtest only supports clearly labelled synthetic history in this MVP")
        labels = {bar.synthetic for bar in bars}
        if len(labels) > 1:
            raise ValueError("Mixed synthetic and provider history is not allowed without a single source label")
        sources = {bar.source for bar in bars}
        if len(sources) > 1:
            raise ValueError("Mixed history sources are not allowed")
        synthetic_history = all(bar.synthetic for bar in bars)

        counts: dict[str, int] = defaultdict(int)
        seen_keys: set[tuple[datetime, str]] = set()
        checked = [self._validate_bar(bar) for bar in bars]
        ordered = sorted(checked, key=lambda item: (item.timestamp, item.pair_address))
        for bar in ordered:
            key = (bar.timestamp, bar.pair_key)
            if key in seen_keys:
                raise ValueError("Duplicate timestamp for the same pair")
            seen_keys.add(key)
            counts[bar.pair_key] += 1
            if counts[bar.pair_key] > self.config.backtest.max_bars_per_token:
                raise ValueError("Backtest token bars exceed configured maximum")

        timestamps = [bar.timestamp for bar in ordered]
        opening_time = min(timestamps) - timedelta(seconds=1)
        db = Database(":memory:")
        account = PaperEngine(db, self.config)
        account.ensure_portfolio(opening_time)

        pending_entries: list[RiskDecision] = []
        prior_decisions: dict[str, RiskDecision] = {}
        last_bar_by_pair: dict[str, HistoricalBar] = {}
        decision_log: list[dict[str, Any]] = []
        equity_curve: list[float] = [float(money(self.config.paper.starting_balance_usd))]

        for timestamp, group_iter in groupby(ordered, key=lambda item: item.timestamp):
            group = list(group_iter)
            by_pair = {bar.pair_key: bar for bar in group}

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
                            snapshot=self._execution_snapshot(bar, bar.open, expected_price_observed_at=bar.timestamp),
                        )
                    else:
                        stop = dec(position["stop_loss_price_usd"])
                        take_profit = position.get("take_profit_price_usd")
                        open_dec = dec(bar.open)
                        if open_dec <= stop:
                            account.close_position(
                                now=timestamp,
                                exit_reason="STOP_LOSS_GAP",
                                snapshot=self._execution_snapshot(bar, bar.open, expected_price_observed_at=bar.timestamp),
                            )
                        elif dec(bar.low) <= stop:
                            account.close_position(
                                now=timestamp,
                                exit_reason="STOP_LOSS",
                                snapshot=self._execution_snapshot(bar, stop, expected_price_observed_at=bar.timestamp),
                            )
                        elif take_profit is not None and dec(bar.high) >= dec(take_profit):
                            target = max(open_dec, dec(take_profit))
                            account.close_position(
                                now=timestamp,
                                exit_reason="TAKE_PROFIT",
                                snapshot=self._execution_snapshot(bar, target, expected_price_observed_at=bar.timestamp),
                            )
            if opened:
                self._append_equity(
                    equity_curve, account, timestamp, ordered,
                    marks={bar.pair_key: bar.open for bar in group},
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
                            snapshot=self._execution_snapshot(bar, bar.open, expected_price_observed_at=bar.timestamp),
                            now=timestamp,
                            requested_notional_usd=float(size),
                            reason=f"BACKTEST_ENTRY_PRIOR_CLOSE_SCORE_{decision.score:.2f}",
                            expected_chain=bar.chain,
                            expected_token_address=bar.token_address,
                            expected_pair_address=bar.pair_address,
                        )
                        if result.ok:
                            entered_trade_id = result.trade_id
                            break
                        if result.reason in {
                            "COOLDOWN_ACTIVE", "INSUFFICIENT_PAPER_CASH",
                            "MAX_OPEN_POSITIONS_REACHED", "LEDGER_RECONCILIATION_FAILED",
                        }:
                            break
                if entered_trade_id is not None:
                    self._append_equity(
                        equity_curve, account, timestamp, ordered,
                        marks={bar.pair_key: bar.open for bar in group},
                    )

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
                            snapshot=self._execution_snapshot(bar, bar.open, expected_price_observed_at=bar.timestamp),
                        )
                    elif dec(bar.low) <= stop:
                        account.close_position(
                            now=timestamp,
                            exit_reason="STOP_LOSS",
                            snapshot=self._execution_snapshot(bar, stop, expected_price_observed_at=bar.timestamp),
                        )
                    else:
                        target = position.get("take_profit_price_usd")
                        if target is not None and dec(bar.high) >= dec(target):
                            account.close_position(
                                now=timestamp,
                                exit_reason="TAKE_PROFIT",
                                snapshot=self._execution_snapshot(
                                    bar, max(dec(bar.open), dec(target)), expected_price_observed_at=bar.timestamp
                                ),
                            )
            # 4) Intrabar mark for drawdown: the worst admissible price the bar showed
            #    (low for an open position), valued with estimated exit costs.
            opened = account.get_open_position()
            if opened:
                self._append_equity(
                    equity_curve, account, timestamp, ordered,
                    marks={bar.pair_key: bar.low for bar in group},
                )

            for bar in group:
                last_bar_by_pair[bar.pair_key] = bar

            # 5) Close-of-bar assessment is stored for the next timestamp only.
            current_decisions: dict[str, RiskDecision] = {}
            for bar in group:
                snapshot = self._point_in_time_snapshot(bar, timestamp, bar.close)
                decision = self.risk.assess(snapshot, timestamp)
                if decision.label == "PAPER_BUY_CANDIDATE":
                    failed_checks = self._decision_integrity_issues(bar, snapshot, timestamp)
                    if failed_checks:
                        decision = decision.model_copy(
                            update={
                                "label": "HOLD_INSUFFICIENT_DATA",
                                "reasons": sorted(set(decision.reasons) | set(failed_checks)),
                            }
                        )
                current_decisions[bar.pair_key] = decision
                decision_log.append(
                    {
                        "timestamp": to_iso(timestamp),
                        "symbol": bar.symbol,
                        "pair_address": bar.pair_address,
                        "score": decision.score,
                        "label": decision.label,
                        "reasons": decision.reasons,
                        "synthetic": bar.synthetic,
                    }
                )
            pending_entries = [
                decision for decision in current_decisions.values()
                if decision.label == "PAPER_BUY_CANDIDATE"
            ]
            prior_decisions = current_decisions

        # 6) Liquidate any open paper position at the final observed close (no future data).
        opened = account.get_open_position()
        if opened:
            position = opened["position"]
            pair_key = f"{position['chain']}:{position['pair_address']}"
            last_bar = last_bar_by_pair[pair_key]
            account.close_position(
                now=last_bar.timestamp,
                exit_reason="END_OF_DATA",
                snapshot=self._execution_snapshot(
                    last_bar, last_bar.close, expected_price_observed_at=last_bar.timestamp
                ),
            )
            self._append_equity(
                equity_curve, account, last_bar.timestamp, ordered,
                marks={last_bar.pair_key: last_bar.close},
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
            equity_curve=equity_curve,
            label="SYNTHETIC_HISTORICAL_BACKTEST" if synthetic_history else "PROVIDER_HISTORICAL_REPLAY",
        )
        data_source = ordered[0].source
        assumptions = list(BACKTEST_ASSUMPTIONS)
        if not synthetic_history:
            assumptions = [item for item in assumptions if "synthetic" not in item.lower()] + BACKTEST_PROVIDER_ASSUMPTIONS
        coverage = {
            "bar_count": len(ordered),
            "token_count": len(counts),
            "first_bar_at": to_iso(min(timestamps)),
            "last_bar_at": to_iso(max(timestamps)),
            "source": data_source,
            "synthetic": synthetic_history,
            "survivorship_limit": (
                "Only deterministic fixture tokens are included; no inference about omitted tokens."
                if synthetic_history else
                "Only locally discovered pools with stored discovery snapshots and OHLCV are replayed; "
                "this is not complete Solana coverage and omitted pools are not inferred."
            ),
            "data_coverage_limit": (
                "Synthetic bars only. No archived historical provider is implemented, so this is a rule simulation, "
                "not a reproduction of market history."
                if synthetic_history else
                "Provider-data replay only. OHLCV candles can skip empty intervals and do not guarantee executable "
                "prices; discovery snapshots exist only from the first local observation."
            ),
        }
        return {
            "started_at": to_iso(opening_time),
            "finished_at": to_iso(max(timestamps)),
            "mode": "SYNTHETIC_HISTORICAL_BACKTEST" if synthetic_history else "PROVIDER_HISTORICAL_REPLAY",
            "data_source": data_source,
            "synthetic": synthetic_history,
            "reconciled": bool(reconciliation["ok"]),
            "reconciliation": reconciliation,
            "metrics": metrics,
            "trades": closed_trades,
            "orders": journal["orders"],
            "ledger": journal["ledger"],
            "decisions": decision_log,
            "coverage": coverage,
            "assumptions": assumptions,
            "note": (
                "SYNTHETIC BACKTEST ONLY. Not genuine history, not a forecast, and not evidence of real profitability."
                if synthetic_history else
                "PROVIDER-DATA PAPER REPLAY ONLY. OHLCV marks and modeled fills are assumptions, not guaranteed "
                "execution; results are not a forecast or proof of profitability."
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

    # ---- validation and point-in-time helpers ---------------------------

    @staticmethod
    def _validate_bar(bar: HistoricalBar) -> HistoricalBar:
        """Normalize timestamps without changing the instant, then verify identities."""

        timestamp = ensure_utc(bar.timestamp)
        snapshot = bar.snapshot
        if snapshot.synthetic != bar.synthetic:
            raise ValueError("Bar and snapshot synthetic labels do not match")
        if (
            snapshot.chain != bar.chain
            or snapshot.token_address != bar.token_address
            or snapshot.pair_address != bar.pair_address
        ):
            raise ValueError("Bar identity does not match its snapshot pair")
        if ensure_utc(snapshot.fetched_at) > timestamp:
            raise ValueError("Bar snapshot is observed after the bar timestamp")
        for name, field in snapshot.fields.items():
            if ensure_utc(field.observed_at) > timestamp:
                raise ValueError(f"Bar field {name!r} is observed after the bar timestamp")
        return bar

    def _decision_integrity_issues(
        self, bar: HistoricalBar, snapshot: TokenSnapshot, timestamp: datetime
    ) -> list[str]:
        """Point-in-time checks that are independent of the risk engine's own critical list."""

        issues: list[str] = []
        for name in self.config.scoring.critical_fields:
            usable, issue = snapshot.field_is_usable(
                name,
                timestamp,
                self.stale_after,
                expected_chain=bar.chain,
                expected_token_address=bar.token_address,
                expected_pair_address=bar.pair_address,
            )
            if not usable and issue:
                issues.append(f"POINT_IN_TIME_{name}_{issue}")
        return issues

    def _point_in_time_snapshot(
        self, bar: HistoricalBar, timestamp: datetime, close_price: object
    ) -> TokenSnapshot:
        """Snapshot as known at the close of ``bar``; source observation times are preserved."""

        replay_snapshot = (
            isinstance(bar.snapshot.raw, dict)
            and isinstance(bar.snapshot.raw.get("replay"), dict)
        )
        if not replay_snapshot:
            return self._execution_snapshot(bar, close_price, expected_price_observed_at=timestamp)
        # Provider replay bars carry the candle's original local receipt time. Do
        # not rewrite it to the decision timestamp; the risk check needs the true
        # observation time for future/staleness decisions.
        snapshot = bar.snapshot.model_copy(deep=True)
        price_field = snapshot.fields["price_usd"].model_copy(deep=True)
        price_field.value = float(close_price)
        snapshot.fields["price_usd"] = price_field
        return snapshot

    @staticmethod
    def _execution_snapshot(
        bar: HistoricalBar,
        execution_price: object,
        *,
        expected_price_observed_at: datetime,
    ) -> TokenSnapshot:
        """Execution-time view for the broker; only a synthetic execution price is overlaid.

        The overlay is valid only for the bar that is executing (identity and timestamp are
        checked by the broker's quote usability rules), and it never rewrites any other field's
        observed_at. The original bar snapshot and its timestamps remain untouched.
        """

        snapshot = bar.snapshot.model_copy(deep=True)
        price_field = snapshot.fields["price_usd"].model_copy(deep=True)
        price_field.value = float(execution_price)
        quote_time = ensure_utc(expected_price_observed_at)
        price_field.observed_at = quote_time
        price_field.verified = True
        snapshot.fields["price_usd"] = price_field
        # Derived execution view only; the source bar snapshot is never mutated.
        snapshot.fetched_at = max(ensure_utc(snapshot.fetched_at), quote_time)
        return snapshot

    def _append_equity(
        self,
        curve: list[float],
        account: PaperEngine,
        timestamp: datetime,
        ordered: list[HistoricalBar],
        *,
        marks: dict[str, float],
    ) -> None:
        """Append cash + net liquidation value of the open position at ``timestamp``.

        ``marks`` maps pair_key to the price that is admissible at this instant
        (the open at the open, the low intrabar, the close at the close). Anything
        not in ``marks`` falls back to the last bar at or before ``timestamp``.
        """

        opened = account.get_open_position()
        if not opened:
            portfolio = account.get_portfolio()
            if portfolio:
                curve.append(float(money(portfolio["cash_balance_usd"])))
            return
        position = opened["position"]
        pair_key = f"{position['chain']}:{position['pair_address']}"
        price_value = marks.get(pair_key)
        candidates = [item for item in ordered if item.pair_key == pair_key and item.timestamp <= timestamp]
        bar = candidates[-1] if candidates else None
        if bar is None:
            return
        price = dec(price_value if price_value is not None else bar.close)
        snapshot = self._execution_snapshot(bar, price, expected_price_observed_at=timestamp)
        mark = account.open_position_view(
            timestamp,
            latest_price=float(price),
            latest_liquidity=snapshot.fields["liquidity_usd"].value,
            quote_observed_at=to_iso(timestamp),
        )
        equity = account.mark_equity(timestamp, mark)
        if equity.get("available"):
            curve.append(float(equity["equity_usd"]))

