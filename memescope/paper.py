from __future__ import annotations

import hashlib
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from memescope.config import Config
from memescope.db import Database, json_dumps, json_loads
from memescope.models import (
    RiskDecision,
    TokenSnapshot,
    ensure_utc,
    parse_iso,
    to_iso,
)

MONEY_STEP = Decimal("0.00000001")
PRICE_STEP = Decimal("0.0000000001")
QTY_STEP = Decimal("0.000000000001")
TOLERANCE = Decimal("0.000001")
LATENCY_ADVERSE_BPS_PER_SECOND = Decimal("5")
LIQUIDITY_PENALTY_FACTOR = Decimal("5")


def dec(value: Any) -> Decimal:
    return Decimal(str(value))


def money(value: Decimal | float | int | str) -> Decimal:
    return dec(value).quantize(MONEY_STEP, rounding=ROUND_HALF_UP)


def price(value: Decimal | float | int | str) -> Decimal:
    return dec(value).quantize(PRICE_STEP, rounding=ROUND_HALF_UP)


def quantity(value: Decimal | float | int | str) -> Decimal:
    return dec(value).quantize(QTY_STEP, rounding=ROUND_HALF_UP)


def fnum(value: Decimal | float | int | None) -> float | None:
    if value is None:
        return None
    return float(value)


@dataclass
class ExecutionResult:
    ok: bool
    status: str
    reason: str
    order_id: int | None = None
    trade_id: int | None = None
    detail: str = ""

    def serializable(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "reason": self.reason,
            "order_id": self.order_id,
            "trade_id": self.trade_id,
            "detail": self.detail,
        }


class PaperEngine:
    """The only execution path in the application: a deterministic paper simulator."""

    def __init__(self, db: Database, config: Config):
        self.db = db
        self.config = config
        self.cfg = config.paper
        self.stale_after = config.app.stale_after_seconds

    # ---- portfolio and reconciliation --------------------------------

    def ensure_portfolio(self, now: datetime) -> None:
        now = ensure_utc(now)
        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT id FROM portfolios WHERE id = 1").fetchone()
            if existing:
                return
            starting = money(self.cfg.starting_balance_usd)
            conn.execute(
                """
                INSERT INTO portfolios(id, starting_balance_usd, cash_balance_usd, realized_pnl_usd, updated_at)
                VALUES (1, ?, ?, 0, ?)
                """,
                (float(starting), float(starting), to_iso(now)),
            )
            conn.execute(
                """
                INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                   balance_after_usd, memo, synthetic)
                VALUES (?, 'OPENING_BALANCE', NULL, NULL, ?, ?, ?, 0)
                """,
                (to_iso(now), float(starting), float(starting), "Configured simulated starting balance"),
            )

    def get_portfolio(self) -> dict[str, Any] | None:
        row = self.db.fetchone("SELECT * FROM portfolios WHERE id = 1")
        return dict(row) if row else None

    def reconcile(self) -> dict[str, Any]:
        portfolio = self.get_portfolio()
        if not portfolio:
            return {"ok": False, "errors": ["PORTFOLIO_NOT_INITIALIZED"], "difference": None}
        rows = self.db.fetchall("SELECT * FROM ledger ORDER BY id ASC")
        running = Decimal("0")
        errors: list[str] = []
        for row in rows:
            running += dec(row["cash_delta_usd"])
            recorded = dec(row["balance_after_usd"])
            if abs(running - recorded) > TOLERANCE:
                errors.append(f"LEDGER_BALANCE_MISMATCH_AT_{row['id']}")
                running = recorded
        cash = dec(portfolio["cash_balance_usd"])
        difference = running - cash
        if abs(difference) > TOLERANCE:
            errors.append("LEDGER_SUM_DOES_NOT_EQUAL_CASH")
        if cash < Decimal("0") and abs(cash) > TOLERANCE:
            errors.append("NEGATIVE_PAPER_CASH")
        open_positions = self.db.fetchone("SELECT COUNT(*) AS c FROM positions WHERE status = 'OPEN'")
        if open_positions and int(open_positions["c"]) > int(self.cfg.max_open_positions):
            errors.append("MAX_OPEN_POSITIONS_EXCEEDED")

        closed_trades = self.db.fetchall("SELECT * FROM trades WHERE status = 'CLOSED'")
        trade_realized = sum((dec(row["realized_pnl_usd"]) for row in closed_trades), Decimal("0"))
        portfolio_realized = dec(portfolio["realized_pnl_usd"])
        if abs(trade_realized - portfolio_realized) > TOLERANCE:
            errors.append("TRADE_PNL_DOES_NOT_EQUAL_PORTFOLIO_REALIZED_PNL")
        for trade in closed_trades:
            raw_pnl = dec(trade["pnl_before_costs_usd"])
            realized = dec(trade["realized_pnl_usd"])
            total_cost = dec(trade["total_costs_usd"])
            if abs((raw_pnl - total_cost) - realized) > TOLERANCE:
                errors.append(f"TRADE_PNL_IDENTITY_MISMATCH_{trade['id']}")
            component_costs = (
                dec(trade["entry_fee_usd"]) + dec(trade["exit_fee_usd"])
                + dec(trade["entry_slippage_usd"]) + dec(trade["exit_slippage_usd"])
            )
            if abs(component_costs - total_cost) > Decimal("0.000005"):
                errors.append(f"TRADE_COST_COMPONENT_MISMATCH_{trade['id']}")
            expected_realized = money(
                dec(trade["exit_gross_usd"]) - dec(trade["exit_fee_usd"])
                - dec(trade["entry_notional_usd"]) - dec(trade["entry_fee_usd"])
            )
            if abs(expected_realized - realized) > TOLERANCE:
                errors.append(f"TRADE_CASH_IDENTITY_MISMATCH_{trade['id']}")

        open_rows = self.db.fetchall("SELECT * FROM positions WHERE status = 'OPEN'")
        open_basis = Decimal("0")
        for position in open_rows:
            trade = self.db.fetchone("SELECT * FROM trades WHERE id = ?", (position["trade_id"],))
            if trade is None:
                errors.append(f"OPEN_POSITION_WITHOUT_TRADE_{position['id']}")
                continue
            if trade["status"] != "OPEN":
                errors.append(f"OPEN_POSITION_TRADE_STATUS_MISMATCH_{position['id']}")
            if abs(dec(position["quantity"]) - dec(trade["quantity"])) > TOLERANCE:
                errors.append(f"POSITION_QUANTITY_MISMATCH_{position['id']}")
            expected_basis = money(dec(trade["entry_notional_usd"]) + dec(trade["entry_fee_usd"]))
            if abs(dec(position["cost_basis_usd"]) - expected_basis) > TOLERANCE:
                errors.append(f"POSITION_COST_BASIS_MISMATCH_{position['id']}")
            open_basis += money(position["cost_basis_usd"])
        expected_cash = money(dec(portfolio["starting_balance_usd"]) + trade_realized - open_basis)
        if abs(expected_cash - cash) > TOLERANCE:
            errors.append("CASH_DOES_NOT_RECONCILE_TO_TRADES")

        return {
            "ok": not errors,
            "errors": errors,
            "cash_balance_usd": float(cash),
            "ledger_sum_usd": float(running),
            "difference_usd": float(difference),
            "trade_realized_pnl_usd": float(trade_realized),
            "ledger_entries": len(rows),
        }

    def get_open_position(self) -> dict[str, Any] | None:
        row = self.db.fetchone("SELECT * FROM positions WHERE status = 'OPEN' LIMIT 1")
        if not row:
            return None
        position = dict(row)
        trade = self.db.fetchone("SELECT * FROM trades WHERE id = ?", (position["trade_id"],))
        return {"position": position, "trade": dict(trade) if trade else None}

    # ---- deterministic assumptions ------------------------------------

    def _simulated_failure(self, probability: float, key: str) -> bool:
        if probability <= 0:
            return False
        if probability >= 1:
            return True
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        draw = int.from_bytes(digest[:8], "big") / float(1 << 64)
        return draw < probability

    def _slippage_bps(self, notional: Decimal, liquidity: Decimal) -> Decimal:
        base = dec(self.cfg.slippage_bps)
        latency = dec(self.cfg.latency_ms) / Decimal("1000") * LATENCY_ADVERSE_BPS_PER_SECOND
        liquidity_penalty = Decimal("0")
        if liquidity > 0:
            liquidity_penalty = notional / liquidity * Decimal("10000") * LIQUIDITY_PENALTY_FACTOR
        total = base + latency + liquidity_penalty
        cap = dec(self.cfg.max_slippage_pct) * Decimal("100")
        return min(total, cap)

    def fresh_quote(
        self,
        snapshot: TokenSnapshot,
        now: datetime,
        *,
        expected_chain: str | None = None,
        expected_token_address: str | None = None,
        expected_pair_address: str | None = None,
    ) -> tuple[Decimal | None, Decimal | None, str | None]:
        """Public wrapper: a quote IS usable only when fresh, verified, and for the right pair."""

        return self._entry_quote(
            snapshot, now,
            expected_chain=expected_chain,
            expected_token_address=expected_token_address,
            expected_pair_address=expected_pair_address,
        )

    def _entry_quote(
        self,
        snapshot: TokenSnapshot,
        now: datetime,
        *,
        expected_chain: str | None = None,
        expected_token_address: str | None = None,
        expected_pair_address: str | None = None,
    ) -> tuple[Decimal | None, Decimal | None, str | None]:
        """Freshness + identity checked quote and liquidity. Any doubt returns an issue code."""

        expected_chain = expected_chain or snapshot.chain
        expected_token_address = expected_token_address or snapshot.token_address
        expected_pair_address = expected_pair_address or snapshot.pair_address
        if snapshot.chain != expected_chain:
            return None, None, "CHAIN_MISMATCH"
        if snapshot.token_address != expected_token_address:
            return None, None, "TOKEN_MISMATCH"
        if snapshot.pair_address != expected_pair_address:
            return None, None, "PAIR_MISMATCH"
        ok_p, issue_p = snapshot.field_is_usable(
            "price_usd", now, self.stale_after,
            expected_chain=expected_chain, expected_token_address=expected_token_address,
            expected_pair_address=expected_pair_address,
        )
        ok_l, issue_l = snapshot.field_is_usable(
            "liquidity_usd", now, self.stale_after,
            expected_chain=expected_chain, expected_token_address=expected_token_address,
            expected_pair_address=expected_pair_address,
        )
        if not ok_p:
            return None, None, f"PRICE_{issue_p or 'UNKNOWN'}"
        if not ok_l:
            return None, None, f"LIQUIDITY_{issue_l or 'UNKNOWN'}"
        try:
            quote = dec(snapshot.fields["price_usd"].value)
            liquidity = dec(snapshot.fields["liquidity_usd"].value)
        except Exception:
            return None, None, "QUOTE_INVALID"
        if not quote.is_finite() or quote <= 0:
            return None, None, "PRICE_INVALID"
        if not liquidity.is_finite() or liquidity <= 0:
            return None, None, "LIQUIDITY_INVALID"
        return quote, liquidity, None

    def _exit_estimate(
        self,
        quote: Decimal,
        liquidity: Decimal,
        position_qty: Decimal,
    ) -> dict[str, Any]:
        """Single deterministic exit-cost model shared by close_position and open-position marks."""

        exit_notional = quantity(position_qty * quote)
        max_exit_notional = money(liquidity * dec(self.cfg.max_position_pct_of_liquidity) / Decimal("100"))
        liquidity_blocked = exit_notional > max_exit_notional + TOLERANCE
        slip_bps = self._slippage_bps(exit_notional, liquidity)
        effective = price(quote * (Decimal("1") - slip_bps / Decimal("10000")))
        gross = money(position_qty * effective)
        fee_rate = dec(self.cfg.taker_fee_bps) / Decimal("10000")
        fee = money(gross * fee_rate)
        net = money(gross - fee)
        slippage_usd = money(position_qty * (quote - effective))
        return {
            "exit_notional_usd": exit_notional,
            "max_exit_notional_usd": max_exit_notional,
            "liquidity_blocked": liquidity_blocked,
            "slippage_bps": slip_bps,
            "effective_price": effective,
            "gross_proceeds_usd": gross,
            "fee_usd": fee,
            "net_proceeds_usd": net,
            "slippage_usd": slippage_usd,
            "estimated_exit_costs_usd": money(fee + slippage_usd),
        }

    # ---- order journal helpers ----------------------------------------

    def _record_order_only(
        self,
        *,
        now: datetime,
        chain: str,
        token_address: str,
        pair_address: str,
        symbol: str,
        side: str,
        status: str,
        reason: str,
        requested_notional: Decimal | None = None,
        requested_quantity: Decimal | None = None,
        quote_price: Decimal | None = None,
        is_synthetic: bool = False,
        trade_id: int | None = None,
        snapshot_id: int | None = None,
        quote_observed_at: str | None = None,
        details: dict[str, Any] | None = None,
        effective_price: Decimal | None = None,
        filled_quantity: Decimal | None = None,
        filled_notional: Decimal | None = None,
        fee: Decimal | None = None,
        slippage: Decimal | None = None,
        fill_ratio: Decimal | None = None,
    ) -> int:
        with self.db.transaction(immediate=True) as conn:
            cursor = conn.execute(
                """
                INSERT INTO orders(
                    trade_id, created_at, chain, token_address, pair_address, symbol, side, status, reason,
                    requested_notional_usd, requested_quantity, quote_price_usd, effective_price_usd,
                    filled_quantity, filled_notional_usd, fee_usd, slippage_usd, fill_ratio, latency_ms,
                    is_synthetic, snapshot_id, quote_observed_at, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade_id, to_iso(now), chain, token_address, pair_address, symbol, side, status, reason,
                    fnum(requested_notional), fnum(requested_quantity), fnum(quote_price), fnum(effective_price),
                    fnum(filled_quantity) or 0.0, fnum(filled_notional) or 0.0, fnum(fee) or 0.0,
                    fnum(slippage) or 0.0, fnum(fill_ratio) or 0.0, int(self.cfg.latency_ms),
                    1 if is_synthetic else 0, snapshot_id, quote_observed_at,
                    json_dumps(details or {}),
                ),
            )
            return int(cursor.lastrowid)

    @staticmethod
    def _reject(
        order_id: int | None, reason: str, detail: str = "", trade_id: int | None = None
    ) -> ExecutionResult:
        return ExecutionResult(
            ok=False, status="REJECTED", reason=reason, order_id=order_id, trade_id=trade_id, detail=detail
        )

    def _cooldown_active(self, now: datetime) -> tuple[bool, str | None]:
        if self.cfg.cooldown_seconds <= 0:
            return False, None
        row = self.db.fetchone(
            "SELECT closed_at FROM trades WHERE status = 'CLOSED' ORDER BY closed_at DESC LIMIT 1"
        )
        if not row or not row["closed_at"]:
            return False, None
        closed_at = parse_iso(row["closed_at"])
        elapsed = (now - closed_at).total_seconds()
        if elapsed < 0 or elapsed < self.cfg.cooldown_seconds:
            return True, f"COOLDOWN_ACTIVE_UNTIL_{to_iso(closed_at.replace(microsecond=0))}"
        return False, None

    # ---- simulated BUY -------------------------------------------------

    def execute_buy(
        self,
        *,
        snapshot: TokenSnapshot,
        now: datetime,
        requested_notional_usd: float,
        reason: str,
        assessment_id: int | None = None,
        snapshot_id: int | None = None,
        expected_chain: str | None = None,
        expected_token_address: str | None = None,
        expected_pair_address: str | None = None,
    ) -> ExecutionResult:
        now = ensure_utc(now)
        self.ensure_portfolio(now)
        recon = self.reconcile()
        if not recon["ok"]:
            return ExecutionResult(False, "BLOCKED", "LEDGER_RECONCILIATION_FAILED", detail=";".join(recon["errors"]))

        chain, token, pair, symbol = (
            snapshot.chain, snapshot.token_address, snapshot.pair_address, snapshot.symbol
        )
        synthetic = snapshot.synthetic
        quote_observed = (
            to_iso(snapshot.fields["price_usd"].observed_at) if "price_usd" in snapshot.fields else None
        )
        details: dict[str, Any] = {
            "assumptions": "deterministic paper fill: quote + configured fee, slippage, latency model, partial-fill rule",
            "fee_bps": self.cfg.taker_fee_bps,
            "base_slippage_bps": self.cfg.slippage_bps,
            "latency_ms": self.cfg.latency_ms,
            "latency_adverse_bps_per_second": float(LATENCY_ADVERSE_BPS_PER_SECOND),
            "liquidity_penalty_factor": float(LIQUIDITY_PENALTY_FACTOR),
            "assessment_id": assessment_id,
        }

        def reject(reason_code: str, extra: dict[str, Any] | None = None) -> ExecutionResult:
            data = dict(details)
            if extra:
                data.update(extra)
            requested_display: Decimal | None = None
            if (
                isinstance(requested_notional_usd, (int, float))
                and not isinstance(requested_notional_usd, bool)
                and math.isfinite(float(requested_notional_usd))
                and requested_notional_usd > 0
            ):
                requested_display = money(requested_notional_usd)
            order_id = self._record_order_only(
                now=now, chain=chain, token_address=token, pair_address=pair, symbol=symbol,
                side="BUY", status="REJECTED", reason=reason_code,
                requested_notional=requested_display, quote_price=None,
                is_synthetic=synthetic, snapshot_id=snapshot_id, quote_observed_at=quote_observed, details=data,
            )
            return self._reject(order_id, reason_code, extra.get("detail", "") if extra else "")

        if isinstance(requested_notional_usd, bool) or not isinstance(requested_notional_usd, (int, float)) or requested_notional_usd <= 0:
            return reject("INVALID_ORDER_NOTIONAL")
        if not math.isfinite(float(requested_notional_usd)):
            return reject("INVALID_ORDER_NOTIONAL")
        requested = money(requested_notional_usd)
        if requested <= 0:
            return reject("INVALID_ORDER_NOTIONAL")

        # Deterministic validation order: portfolio state first, then quote identity/freshness,
        # then cooldown, cash, configured position cap, observed liquidity, simulated failure.
        # Any rejection writes only a REJECTED order row and never touches cash or positions.
        if self.get_open_position() is not None:
            return reject("MAX_OPEN_POSITIONS_REACHED")

        quote, liquidity, quote_issue = self._entry_quote(
            snapshot, now,
            expected_chain=expected_chain,
            expected_token_address=expected_token_address,
            expected_pair_address=expected_pair_address,
        )
        if quote_issue:
            return reject("ENTRY_QUOTE_UNAVAILABLE", {"detail": quote_issue})

        cooldown, cooldown_reason = self._cooldown_active(now)
        if cooldown:
            return reject("COOLDOWN_ACTIVE", {"detail": cooldown_reason or ""})

        portfolio = self.get_portfolio()
        assert portfolio is not None
        cash = money(portfolio["cash_balance_usd"])
        if requested > cash:
            return reject("INSUFFICIENT_PAPER_CASH", {"requested_usd": float(requested), "available_cash_usd": float(cash)})

        max_cash_order = money(cash * dec(self.cfg.max_position_pct_of_cash) / Decimal("100"))
        if requested > max_cash_order + TOLERANCE:
            return reject(
                "MAX_POSITION_CASH_LIMIT",
                {"requested_usd": float(requested), "max_order_usd": float(max_cash_order)},
            )

        assert quote is not None and liquidity is not None
        details["quote_price_usd"] = float(quote)
        details["liquidity_usd"] = float(liquidity)

        max_liq_order = money(liquidity * dec(self.cfg.max_position_pct_of_liquidity) / Decimal("100"))
        if requested > max_liq_order + TOLERANCE:
            return reject(
                "ORDER_EXCEEDS_LIQUIDITY_LIMIT",
                {"requested_usd": float(requested), "max_liquidity_order_usd": float(max_liq_order)},
            )

        failure_key = f"BUY:{chain}:{token}:{pair}:{requested}:{quote_observed}"
        if self._simulated_failure(self.cfg.buy_failure_probability, failure_key):
            return reject("SIMULATED_BUY_FAILURE")

        fill_ratio = Decimal("1")
        if self.cfg.allow_partial_fills and requested > max_liq_order * Decimal("0.5"):
            fill_ratio = dec(self.cfg.partial_fill_ratio)
        fill_ratio = min(Decimal("1"), max(Decimal("0"), fill_ratio))
        filled_notional = money(requested * fill_ratio)
        if filled_notional < Decimal("0.01"):
            return reject("FILL_TOO_SMALL")

        fee_rate = dec(self.cfg.taker_fee_bps) / Decimal("10000")
        fee = money(filled_notional * fee_rate)
        total_debit = money(filled_notional + fee)
        if total_debit > cash + TOLERANCE:
            return reject("INSUFFICIENT_PAPER_CASH", {"required_usd": float(total_debit), "available_cash_usd": float(cash)})

        slip_bps = self._slippage_bps(filled_notional, liquidity)
        effective = price(quote * (Decimal("1") + slip_bps / Decimal("10000")))
        filled_quantity = quantity(filled_notional / effective)
        if filled_quantity <= 0:
            return reject("FILL_TOO_SMALL")
        slippage_usd = money(filled_quantity * (effective - quote))
        total_costs = money(fee + slippage_usd)
        stop_price = price(effective * (Decimal("1") - dec(self.cfg.stop_loss_pct) / Decimal("100")))
        take_profit_price = price(effective * (Decimal("1") + dec(self.cfg.take_profit_pct) / Decimal("100")))
        details.update(
            {
                "fill_ratio": float(fill_ratio),
                "slippage_bps": float(slip_bps),
                "filled_notional_usd": float(filled_notional),
                "fee_usd": float(fee),
                "slippage_usd": float(slippage_usd),
                "effective_price_usd": float(effective),
                "stop_loss_price_usd": float(stop_price),
                "take_profit_price_usd": float(take_profit_price),
                "remaining_unfilled_cancelled_usd": float(requested - filled_notional),
            }
        )

        order_status = "FILLED" if fill_ratio >= Decimal("0.999999") else "PARTIAL"
        try:
            with self.db.transaction(immediate=True) as conn:
                row = conn.execute("SELECT * FROM portfolios WHERE id = 1").fetchone()
                if row is None:
                    raise RuntimeError("PORTFOLIO_MISSING")
                live_cash = money(row["cash_balance_usd"])
                if live_cash + TOLERANCE < total_debit:
                    return self._reject(None, "INSUFFICIENT_PAPER_CASH")
                open_row = conn.execute("SELECT id FROM positions WHERE status = 'OPEN' LIMIT 1").fetchone()
                if open_row:
                    return self._reject(None, "MAX_OPEN_POSITIONS_REACHED")
                final_cash = money(live_cash - total_debit)
                trade_cursor = conn.execute(
                    """
                    INSERT INTO trades(
                        mode, chain, token_address, pair_address, symbol, status, opened_at,
                        quantity, entry_quote_price_usd, entry_fill_price_usd, entry_notional_usd,
                        entry_fee_usd, entry_slippage_usd, total_costs_usd, realized_pnl_usd,
                        pnl_before_costs_usd, entry_reason, entry_assessment_id, synthetic
                    ) VALUES ('FORWARD_PAPER', ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                    """,
                    (
                        chain, token, pair, symbol, to_iso(now), float(filled_quantity),
                        float(price(quote)), float(effective), float(filled_notional), float(fee),
                        float(slippage_usd), float(total_costs), reason, assessment_id, 1 if synthetic else 0,
                    ),
                )
                trade_id = int(trade_cursor.lastrowid)
                order_cursor = conn.execute(
                    """
                    INSERT INTO orders(
                        trade_id, created_at, chain, token_address, pair_address, symbol, side, status, reason,
                        requested_notional_usd, quote_price_usd, effective_price_usd, filled_quantity,
                        filled_notional_usd, fee_usd, slippage_usd, fill_ratio, latency_ms, is_synthetic,
                        snapshot_id, quote_observed_at, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_id, to_iso(now), chain, token, pair, symbol, order_status, reason,
                        float(requested), float(price(quote)), float(effective), float(filled_quantity),
                        float(filled_notional), float(fee), float(slippage_usd), float(fill_ratio),
                        int(self.cfg.latency_ms), 1 if synthetic else 0, snapshot_id, quote_observed,
                        json_dumps(details),
                    ),
                )
                order_id = int(order_cursor.lastrowid)
                conn.execute(
                    """
                    INSERT INTO positions(
                        trade_id, chain, token_address, pair_address, symbol, quantity, cost_basis_usd,
                        entry_quote_price_usd, entry_fill_price_usd, opened_at, stop_loss_price_usd,
                        take_profit_price_usd, status, synthetic, entry_snapshot_id, entry_assessment_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
                    """,
                    (
                        trade_id, chain, token, pair, symbol, float(filled_quantity), float(total_debit),
                        float(price(quote)), float(effective), to_iso(now), float(stop_price),
                        float(take_profit_price), 1 if synthetic else 0, snapshot_id, assessment_id,
                    ),
                )
                after_notional = money(live_cash - filled_notional)
                conn.execute(
                    """
                    INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                       balance_after_usd, memo, synthetic)
                    VALUES (?, 'BUY_NOTIONAL', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        to_iso(now), order_id, trade_id, float(-filled_notional), float(after_notional),
                        f"Paper buy {symbol}: filled notional", 1 if synthetic else 0,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                       balance_after_usd, memo, synthetic)
                    VALUES (?, 'BUY_FEE', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        to_iso(now), order_id, trade_id, float(-fee), float(final_cash),
                        f"Paper buy {symbol}: simulated fee", 1 if synthetic else 0,
                    ),
                )
                conn.execute(
                    "UPDATE portfolios SET cash_balance_usd = ?, updated_at = ? WHERE id = 1",
                    (float(final_cash), to_iso(now)),
                )
        except sqlite3.IntegrityError:
            return ExecutionResult(False, "REJECTED", "MAX_OPEN_POSITIONS_REACHED")

        return ExecutionResult(
            ok=True, status=order_status, reason=reason, order_id=order_id, trade_id=trade_id,
            detail=f"Paper BUY filled {float(fill_ratio):.0%} for ${float(filled_notional):.2f}",
        )

    # ---- simulated SELL ------------------------------------------------

    def _blocked_sell(
        self,
        *,
        now: datetime,
        position: dict[str, Any],
        reason: str,
        quote: Decimal | None,
        snapshot_id: int | None,
        quote_observed_at: str | None,
        details: dict[str, Any] | None = None,
    ) -> ExecutionResult:
        data = {
            "assumptions": "exit blocked; position remains open and is not silently marked as sold",
            "blocked_reason": reason,
        }
        data.update(details or {})
        order_id = self._record_order_only(
            now=now,
            chain=position["chain"],
            token_address=position["token_address"],
            pair_address=position["pair_address"],
            symbol=position["symbol"],
            side="SELL",
            status="BLOCKED",
            reason=reason,
            requested_quantity=dec(position["quantity"]),
            quote_price=quote,
            is_synthetic=bool(position["synthetic"]),
            trade_id=position["trade_id"],
            snapshot_id=snapshot_id,
            quote_observed_at=quote_observed_at,
            details=data,
        )
        return ExecutionResult(
            ok=False, status="BLOCKED", reason=reason, order_id=order_id,
            trade_id=int(position["trade_id"]), detail="Paper sell blocked; no ledger entry was created.",
        )

    def close_position(
        self,
        *,
        now: datetime,
        exit_reason: str,
        snapshot: TokenSnapshot | None,
        assessment_id: int | None = None,
        snapshot_id: int | None = None,
    ) -> ExecutionResult:
        now = ensure_utc(now)
        self.ensure_portfolio(now)
        recon = self.reconcile()
        if not recon["ok"]:
            return ExecutionResult(False, "BLOCKED", "LEDGER_RECONCILIATION_FAILED", detail=";".join(recon["errors"]))
        opened = self.get_open_position()
        if not opened:
            return ExecutionResult(False, "REJECTED", "NO_OPEN_PAPER_POSITION")
        position = opened["position"]
        trade = opened["trade"]
        assert trade is not None
        trade_id = int(position["trade_id"])
        position_qty = quantity(position["quantity"])
        synthetic = bool(position["synthetic"])

        def blocked(reason_code: str, quote_value: Decimal | None = None, extra: dict[str, Any] | None = None) -> ExecutionResult:
            return self._blocked_sell(
                now=now, position=position, reason=reason_code, quote=quote_value,
                snapshot_id=snapshot_id, quote_observed_at=(
                    to_iso(snapshot.fields["price_usd"].observed_at)
                    if snapshot and "price_usd" in snapshot.fields else None
                ),
                details=extra,
            )

        if snapshot is None:
            return blocked("EXIT_QUOTE_UNAVAILABLE", extra={"detail": "No observation for open position"})

        quote, liquidity, quote_issue = self._entry_quote(
            snapshot, now,
            expected_chain=position["chain"],
            expected_token_address=position["token_address"],
            expected_pair_address=position["pair_address"],
        )
        if quote_issue:
            reason = "EXIT_QUOTE_MISMATCH" if quote_issue.endswith("_MISMATCH") else "EXIT_QUOTE_UNAVAILABLE"
            return blocked(reason, quote, {"detail": quote_issue})
        assert quote is not None and liquidity is not None
        quote_observed = to_iso(snapshot.fields["price_usd"].observed_at)

        failure_key = f"SELL:{position['chain']}:{position['token_address']}:{position_qty}:{quote_observed}:{exit_reason}"
        if self._simulated_failure(self.cfg.sell_failure_probability, failure_key):
            return blocked("SIMULATED_SELL_FAILURE", quote)

        estimate = self._exit_estimate(quote, liquidity, position_qty)
        if estimate["liquidity_blocked"]:
            return blocked(
                "EXIT_EXCEEDS_LIQUIDITY_LIMIT",
                quote,
                {
                    "exit_notional_usd": float(estimate["exit_notional_usd"]),
                    "max_exit_usd": float(estimate["max_exit_notional_usd"]),
                    "liquidity_usd": float(liquidity),
                },
            )

        slip_bps = estimate["slippage_bps"]
        effective = estimate["effective_price"]
        if effective <= 0:
            return blocked("EXIT_PRICE_INVALID", quote)
        gross = estimate["gross_proceeds_usd"]
        fee = estimate["fee_usd"]
        net = estimate["net_proceeds_usd"]
        slippage_usd = estimate["slippage_usd"]
        cost_basis = money(position["cost_basis_usd"])
        realized = money(net - cost_basis)
        raw_pnl = money(position_qty * (quote - dec(position["entry_quote_price_usd"])))
        total_costs = money(raw_pnl - realized)
        details = {
            "exit_reason": exit_reason,
            "quote_price_usd": float(quote),
            "effective_price_usd": float(effective),
            "slippage_bps": float(slip_bps),
            "fee_usd": float(fee),
            "slippage_usd": float(slippage_usd),
            "gross_proceeds_usd": float(gross),
            "net_proceeds_usd": float(net),
            "pnl_before_costs_usd": float(raw_pnl),
            "realized_pnl_usd": float(realized),
            "total_costs_usd": float(total_costs),
            "assessment_id": assessment_id,
            "assumptions": "exit at current quote minus deterministic slippage/fee; gap and thin-pool risk can make real fills worse",
        }

        with self.db.transaction(immediate=True) as conn:
            fresh_position = conn.execute("SELECT * FROM positions WHERE id = ? AND status = 'OPEN'", (position["id"],)).fetchone()
            if not fresh_position:
                return ExecutionResult(False, "REJECTED", "NO_OPEN_PAPER_POSITION", trade_id=trade_id)
            portfolio = conn.execute("SELECT * FROM portfolios WHERE id = 1").fetchone()
            if not portfolio:
                return ExecutionResult(False, "BLOCKED", "PORTFOLIO_MISSING", trade_id=trade_id)
            cash_before = money(portfolio["cash_balance_usd"])
            realized_before = money(portfolio["realized_pnl_usd"])
            cash_after_gross = money(cash_before + gross)
            cash_final = money(cash_after_gross - fee)
            realized_final = money(realized_before + realized)
            order_cursor = conn.execute(
                """
                INSERT INTO orders(
                    trade_id, created_at, chain, token_address, pair_address, symbol, side, status, reason,
                    requested_quantity, quote_price_usd, effective_price_usd, filled_quantity,
                    filled_notional_usd, fee_usd, slippage_usd, fill_ratio, latency_ms, is_synthetic,
                    snapshot_id, quote_observed_at, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'SELL', 'FILLED', ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    trade_id, to_iso(now), position["chain"], position["token_address"], position["pair_address"],
                    position["symbol"], exit_reason, float(position_qty), float(price(quote)), float(effective),
                    float(position_qty), float(gross), float(fee), float(slippage_usd), int(self.cfg.latency_ms),
                    1 if synthetic else 0, snapshot_id, quote_observed, json_dumps(details),
                ),
            )
            order_id = int(order_cursor.lastrowid)
            conn.execute(
                """
                UPDATE trades SET
                    status = 'CLOSED', closed_at = ?, exit_quote_price_usd = ?, exit_fill_price_usd = ?,
                    exit_gross_usd = ?, exit_fee_usd = ?, exit_slippage_usd = ?, total_costs_usd = ?,
                    realized_pnl_usd = ?, pnl_before_costs_usd = ?, exit_reason = ?, exit_assessment_id = ?
                WHERE id = ?
                """,
                (
                    to_iso(now), float(price(quote)), float(effective), float(gross), float(fee),
                    float(slippage_usd), float(total_costs), float(realized), float(raw_pnl),
                    exit_reason, assessment_id, trade_id,
                ),
            )
            conn.execute(
                "UPDATE positions SET status = 'CLOSED', closed_at = ? WHERE id = ?",
                (to_iso(now), position["id"]),
            )
            conn.execute(
                """
                INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                   balance_after_usd, memo, synthetic)
                VALUES (?, 'SELL_PROCEEDS', ?, ?, ?, ?, ?, ?)
                """,
                (
                    to_iso(now), order_id, trade_id, float(gross), float(cash_after_gross),
                    f"Paper sell {position['symbol']}: gross simulated proceeds", 1 if synthetic else 0,
                ),
            )
            conn.execute(
                """
                INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                   balance_after_usd, memo, synthetic)
                VALUES (?, 'SELL_FEE', ?, ?, ?, ?, ?, ?)
                """,
                (
                    to_iso(now), order_id, trade_id, float(-fee), float(cash_final),
                    f"Paper sell {position['symbol']}: simulated fee", 1 if synthetic else 0,
                ),
            )
            conn.execute(
                """
                UPDATE portfolios SET cash_balance_usd = ?, realized_pnl_usd = ?, updated_at = ?
                WHERE id = 1
                """,
                (float(cash_final), float(realized_final), to_iso(now)),
            )

        return ExecutionResult(
            ok=True, status="FILLED", reason=exit_reason, order_id=order_id, trade_id=trade_id,
            detail=f"Paper SELL closed position; realized PnL ${float(realized):.4f}",
        )

    # ---- strategy hooks -------------------------------------------------

    def evaluate_open_position(
        self,
        *,
        now: datetime,
        snapshot: TokenSnapshot | None,
        decision: RiskDecision | None,
        assessment_id: int | None = None,
        snapshot_id: int | None = None,
    ) -> ExecutionResult | None:
        opened = self.get_open_position()
        if not opened:
            return None
        position = opened["position"]
        if snapshot is None or (
            snapshot.chain != position["chain"]
            or snapshot.token_address != position["token_address"]
            or snapshot.pair_address != position["pair_address"]
        ):
            return self.close_position(
                now=now, exit_reason="QUOTE_UNAVAILABLE", snapshot=None,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
            )

        quote, _, issue = self._entry_quote(
            snapshot, now,
            expected_chain=position["chain"],
            expected_token_address=position["token_address"],
            expected_pair_address=position["pair_address"],
        )
        if issue or quote is None:
            return self.close_position(
                now=now, exit_reason="QUOTE_UNAVAILABLE", snapshot=snapshot,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
            )

        if quote <= dec(position["stop_loss_price_usd"]):
            return self.close_position(
                now=now, exit_reason="STOP_LOSS", snapshot=snapshot,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
            )
        if decision is None or decision.label != "PAPER_BUY_CANDIDATE":
            return self.close_position(
                now=now, exit_reason="RISK_DETERIORATION", snapshot=snapshot,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
            )
        take_profit = position.get("take_profit_price_usd")
        if take_profit is not None and quote >= dec(take_profit):
            return self.close_position(
                now=now, exit_reason="TAKE_PROFIT", snapshot=snapshot,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
            )
        return None

    def maybe_enter_forward(
        self,
        *,
        now: datetime,
        decisions: list[RiskDecision],
        snapshots: list[tuple[int, TokenSnapshot]],
        assessment_ids: dict[int, int],
    ) -> list[ExecutionResult]:
        self.ensure_portfolio(now)
        if self.get_open_position() is not None:
            return []
        portfolio = self.get_portfolio()
        if not portfolio:
            return []
        cash = money(portfolio["cash_balance_usd"])
        order_size = money(cash * dec(self.cfg.max_position_pct_of_cash) / Decimal("100"))
        if order_size < Decimal("0.01"):
            return []

        candidates = sorted(
            [decision for decision in decisions if decision.label == "PAPER_BUY_CANDIDATE"],
            key=lambda item: (-item.score, item.pair_address),
        )
        snapshot_by_id = {snapshot_id: snapshot for snapshot_id, snapshot in snapshots}
        results: list[ExecutionResult] = []
        for candidate in candidates:
            snapshot = snapshot_by_id.get(candidate.snapshot_id or -1)
            if snapshot is None:
                continue
            result = self.execute_buy(
                snapshot=snapshot,
                now=now,
                requested_notional_usd=float(order_size),
                reason=f"AUTO_ENTRY_SCORE_{candidate.score:.2f}",
                assessment_id=assessment_ids.get(candidate.snapshot_id or -1),
                snapshot_id=candidate.snapshot_id,
            )
            results.append(result)
            if result.ok:
                break
            # A portfolio-level blocker (cooldown, cash, recon) will block every candidate.
            if result.reason in {
                "COOLDOWN_ACTIVE", "INSUFFICIENT_PAPER_CASH", "MAX_OPEN_POSITIONS_REACHED",
                "LEDGER_RECONCILIATION_FAILED", "MAX_POSITION_CASH_LIMIT",
            }:
                break
        return results

    # ---- read helpers ---------------------------------------------------

    def journal(self, limit: int = 200) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 1000))
        orders = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (safe_limit,)
        )]
        for order in orders:
            order["details"] = json_loads(order.pop("details_json"), {})
            order["is_synthetic"] = bool(order["is_synthetic"])
        trades = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (safe_limit,)
        )]
        for trade in trades:
            trade["synthetic"] = bool(trade["synthetic"])
        ledger = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM ledger ORDER BY id DESC LIMIT ?", (safe_limit,)
        )]
        for entry in ledger:
            entry["synthetic"] = bool(entry["synthetic"])
        return {"orders": orders, "trades": trades, "ledger": ledger, "reconciliation": self.reconcile()}

    def open_position_view(
        self,
        now: datetime,
        latest_price: float | None = None,
        *,
        latest_liquidity: float | None = None,
        quote_observed_at: str | None = None,
    ) -> dict[str, Any] | None:
        """Open paper position marked at a fresh quote.

        Separates gross unrealized PnL from estimated exit costs (same fee/slippage
        model as ``close_position``) and net liquidation PnL. If the exit cost
        assumption or a required quote is unavailable, values stay ``None``
        rather than silently zero.
        """

        opened = self.get_open_position()
        if not opened:
            return None
        position = dict(opened["position"])
        trade = dict(opened["trade"]) if opened["trade"] else None
        position["synthetic"] = bool(position["synthetic"])
        cost_basis = money(position["cost_basis_usd"])
        view: dict[str, Any] = {
            "position": position,
            "trade": trade,
            "mark_observed_at": quote_observed_at,
            "latest_price_usd": None,
            "latest_liquidity_usd": None,
            "gross_market_value_usd": None,
            "gross_unrealized_pnl_usd": None,
            "gross_unrealized_pnl_pct": None,
            "estimated_exit_fee_usd": None,
            "estimated_exit_slippage_usd": None,
            "estimated_exit_costs_usd": None,
            "net_liquidation_value_usd": None,
            "net_unrealized_pnl_usd": None,
            "net_unrealized_pnl_pct": None,
            "valuation_status": "UNAVAILABLE",
            "valuation_reason": "NO_FRESH_QUOTE",
            # Legacy field names kept for the existing UI: net-of-estimated-exit-costs.
            "unrealized_pnl_usd": None,
            "unrealized_pnl_pct": None,
        }
        if latest_price is None or latest_price <= 0 or not math.isfinite(float(latest_price)):
            return view
        quote = dec(latest_price)
        qty = dec(position["quantity"])
        gross_market = money(qty * quote)
        gross_unrealized = money(gross_market - cost_basis)
        view.update(
            {
                "latest_price_usd": float(quote),
                "gross_market_value_usd": float(gross_market),
                "gross_unrealized_pnl_usd": float(gross_unrealized),
                "gross_unrealized_pnl_pct": float(gross_unrealized / cost_basis * Decimal("100")),
            }
        )
        if latest_liquidity is None or latest_liquidity <= 0 or not math.isfinite(float(latest_liquidity)):
            view["valuation_reason"] = "NO_FRESH_LIQUIDITY"
            return view
        estimate = self._exit_estimate(quote, dec(latest_liquidity), qty)
        net_unrealized = money(estimate["net_proceeds_usd"] - cost_basis)
        view.update(
            {
                "latest_liquidity_usd": float(dec(latest_liquidity)),
                "estimated_exit_fee_usd": float(estimate["fee_usd"]),
                "estimated_exit_slippage_usd": float(estimate["slippage_usd"]),
                "estimated_exit_costs_usd": float(estimate["estimated_exit_costs_usd"]),
                "net_liquidation_value_usd": float(estimate["net_proceeds_usd"]),
                "net_unrealized_pnl_usd": float(net_unrealized),
                "net_unrealized_pnl_pct": float(net_unrealized / cost_basis * Decimal("100")),
                "unrealized_pnl_usd": float(net_unrealized),
                "unrealized_pnl_pct": float(net_unrealized / cost_basis * Decimal("100")),
                "valuation_status": "ESTIMATED",
            }
        )
        if estimate["liquidity_blocked"]:
            view["valuation_status"] = "ESTIMATED_EXIT_BLOCKED_BY_LIQUIDITY"
            view["valuation_reason"] = "EXIT_EXCEEDS_LIQUIDITY_LIMIT"
        else:
            view["valuation_reason"] = None
        return view

    def mark_equity(self, now: datetime, mark: dict[str, Any] | None) -> dict[str, Any]:
        """Portfolio equity = paper cash + net liquidation value of the open position.

        Realized PnL is already reflected in cash and is never added a second time.
        Missing/stale marks leave equity unavailable instead of guessing a price.
        """

        portfolio = self.get_portfolio()
        if not portfolio:
            return {"available": False, "reason": "PORTFOLIO_NOT_INITIALIZED"}
        cash = money(portfolio["cash_balance_usd"])
        if not self.get_open_position():
            equity = cash
            return {
                "available": True,
                "reason": None,
                "marked_at": to_iso(now),
                "cash_balance_usd": float(cash),
                "net_liquidation_value_usd": 0.0,
                "equity_usd": float(equity),
                "estimated_exit_costs_usd": 0.0,
            }
        if not mark or mark.get("valuation_status") != "ESTIMATED":
            return {
                "available": False,
                "reason": (mark or {}).get("valuation_reason") or "NO_FRESH_MARK",
                "marked_at": to_iso(now),
                "cash_balance_usd": float(cash),
                "net_liquidation_value_usd": None,
                "equity_usd": None,
                "estimated_exit_costs_usd": None,
            }
        net_value = money(mark["net_liquidation_value_usd"])
        equity = money(cash + net_value)
        return {
            "available": True,
            "reason": None,
            "marked_at": to_iso(now),
            "cash_balance_usd": float(cash),
            "net_liquidation_value_usd": float(net_value),
            "equity_usd": float(equity),
            "estimated_exit_costs_usd": float(mark["estimated_exit_costs_usd"]),
        }

