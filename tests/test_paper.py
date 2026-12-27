from __future__ import annotations

from datetime import timedelta

import pytest

from memescope.db import Database
from memescope.paper import PaperEngine
from memescope.risk import RiskEngine
from tests.helpers import FIXED_NOW, at, by_symbol, clone


@pytest.fixture
def paper_db(config):
    config.paper.cooldown_seconds = 0
    database = Database(":memory:")
    engine = PaperEngine(database, config)
    engine.ensure_portfolio(FIXED_NOW)
    return database, engine


def ledger_sum(db: Database) -> float:
    rows = db.fetchall("SELECT cash_delta_usd FROM ledger")
    return sum(float(row["cash_delta_usd"]) for row in rows)


def cash(db: Database) -> float:
    return float(db.fetchone("SELECT cash_balance_usd FROM portfolios WHERE id = 1")["cash_balance_usd"])


def count(db: Database, table: str) -> int:
    return int(db.fetchone(f"SELECT COUNT(*) AS c FROM {table}")["c"])


def test_initial_paper_balance_is_reconciled(paper_db):
    db, engine = paper_db
    portfolio = engine.get_portfolio()
    assert portfolio["starting_balance_usd"] == 30.0
    assert portfolio["cash_balance_usd"] == 30.0
    assert ledger_sum(db) == pytest.approx(30.0, abs=1e-8)
    report = engine.reconcile()
    assert report["ok"] is True
    assert report["errors"] == []


def test_30_dollar_balance_cannot_fund_larger_order(paper_db, snapshots):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    ledger_before = count(db, "ledger")

    result = engine.execute_buy(
        snapshot=good, now=FIXED_NOW, requested_notional_usd=31.0, reason="TEST_OVER_CASH"
    )

    assert result.ok is False
    assert result.status == "REJECTED"
    assert result.reason == "INSUFFICIENT_PAPER_CASH"
    assert cash(db) == 30.0
    assert count(db, "trades") == 0
    assert count(db, "ledger") == ledger_before
    assert engine.get_open_position() is None
    assert engine.reconcile()["ok"] is True


def test_configured_position_limit_rejects_oversized_order(paper_db, snapshots):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    result = engine.execute_buy(
        snapshot=good, now=FIXED_NOW, requested_notional_usd=6.01, reason="TEST_MAX_CASH_LIMIT"
    )
    assert result.ok is False
    assert result.reason == "MAX_POSITION_CASH_LIMIT"
    assert cash(db) == 30.0
    ledger_before = count(db, "ledger")

    allowed = engine.execute_buy(
        snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="TEST_ALLOWED"
    )
    assert allowed.ok is True
    assert allowed.status == "FILLED"
    assert cash(db) < 30.0
    assert count(db, "ledger") == ledger_before + 2
    assert ledger_sum(db) == pytest.approx(cash(db), abs=1e-7)
    assert engine.reconcile()["ok"] is True


def test_buy_and_sell_accounting_reconciles_with_fees_and_slippage(paper_db, snapshots):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    buy = engine.execute_buy(
        snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="TEST_ENTRY"
    )
    assert buy.ok is True
    assert buy.status == "FILLED"
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (buy.order_id,))
    assert order["fee_usd"] > 0
    assert order["slippage_usd"] > 0
    assert order["effective_price_usd"] > order["quote_price_usd"]
    assert cash(db) == pytest.approx(30.0 - order["filled_notional_usd"] - order["fee_usd"], abs=1e-7)

    exit_time = FIXED_NOW + timedelta(minutes=2)
    exit_snapshot = at(good, exit_time, price=0.00060)
    sell = engine.close_position(
        now=exit_time, exit_reason="TEST_EXIT", snapshot=exit_snapshot
    )
    assert sell.ok is True
    trade = db.fetchone("SELECT * FROM trades WHERE id = ?", (buy.trade_id,))
    assert trade["status"] == "CLOSED"
    assert trade["realized_pnl_usd"] > 0
    assert trade["exit_fee_usd"] > 0
    assert trade["exit_slippage_usd"] > 0
    assert trade["pnl_before_costs_usd"] == pytest.approx(
        trade["realized_pnl_usd"] + trade["total_costs_usd"], abs=1e-7
    )
    assert trade["total_costs_usd"] == pytest.approx(
        trade["entry_fee_usd"] + trade["exit_fee_usd"]
        + trade["entry_slippage_usd"] + trade["exit_slippage_usd"],
        abs=1e-5,
    )
    assert cash(db) == pytest.approx(30.0 + trade["realized_pnl_usd"], abs=1e-7)
    assert ledger_sum(db) == pytest.approx(cash(db), abs=1e-7)
    report = engine.reconcile()
    assert report["ok"] is True, report["errors"]


def test_buy_honours_observed_liquidity_limit(paper_db, snapshots):
    db, engine = paper_db
    thin = clone(by_symbol(snapshots, "SYN-GOOD"))
    thin.fields["liquidity_usd"].value = 500.0
    result = engine.execute_buy(
        snapshot=thin, now=FIXED_NOW, requested_notional_usd=6.0, reason="TEST_THIN_POOL"
    )
    assert result.ok is False
    assert result.reason == "ORDER_EXCEEDS_LIQUIDITY_LIMIT"
    assert cash(db) == 30.0
    assert engine.get_open_position() is None


def test_partial_fill_uses_only_filled_notional(paper_db, snapshots):
    db, engine = paper_db
    thin_but_allowed = clone(by_symbol(snapshots, "SYN-GOOD"))
    thin_but_allowed.fields["liquidity_usd"].value = 2000.0
    result = engine.execute_buy(
        snapshot=thin_but_allowed, now=FIXED_NOW, requested_notional_usd=6.0, reason="TEST_PARTIAL"
    )
    assert result.ok is True
    assert result.status == "PARTIAL"
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert order["fill_ratio"] == pytest.approx(0.65, abs=1e-8)
    assert order["filled_notional_usd"] == pytest.approx(3.9, abs=1e-8)
    assert cash(db) == pytest.approx(30.0 - 3.9 - order["fee_usd"], abs=1e-7)
    assert ledger_sum(db) == pytest.approx(cash(db), abs=1e-7)
    position = engine.get_open_position()["position"]
    assert position["cost_basis_usd"] == pytest.approx(3.9 + order["fee_usd"], abs=1e-7)
    assert engine.reconcile()["ok"] is True


def test_only_one_open_position_by_default(paper_db, snapshots):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    first = engine.execute_buy(snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="FIRST")
    assert first.ok is True
    cash_after_first = cash(db)
    second = engine.execute_buy(
        snapshot=clone(good), now=FIXED_NOW + timedelta(seconds=1),
        requested_notional_usd=6.0, reason="SECOND",
    )
    assert second.ok is False
    assert second.reason == "MAX_OPEN_POSITIONS_REACHED"
    assert cash(db) == cash_after_first
    assert count(db, "positions") == 1
    assert engine.reconcile()["ok"] is True


def test_stop_loss_is_simulator_only_and_can_gap_worse_than_stop(paper_db, snapshots, config):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    risk = RiskEngine(config)
    buy = engine.execute_buy(snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="ENTRY")
    assert buy.ok
    position = engine.get_open_position()["position"]
    stop_price = position["stop_loss_price_usd"]
    exit_time = FIXED_NOW + timedelta(minutes=3)
    gap_snapshot = clone(good)
    for field in gap_snapshot.fields.values():
        field.observed_at = exit_time
    gap_snapshot.fetched_at = exit_time
    gap_snapshot.observed_at = exit_time
    gap_snapshot.fields["price_usd"].value = stop_price * 0.80
    decision = risk.assess(good, exit_time)
    result = engine.evaluate_open_position(
        now=exit_time, snapshot=gap_snapshot, decision=decision
    )
    assert result is not None and result.ok is True
    assert result.reason == "STOP_LOSS"
    trade = db.fetchone("SELECT * FROM trades WHERE id = ?", (buy.trade_id,))
    assert trade["closed_at"] == exit_time.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert trade["exit_quote_price_usd"] == pytest.approx(stop_price * 0.80, rel=1e-8)
    assert trade["realized_pnl_usd"] < 0
    assert cash(db) == pytest.approx(30.0 + trade["realized_pnl_usd"], abs=1e-7)
    assert engine.reconcile()["ok"] is True


def test_deterministic_sell_failure_blocks_exit_without_ledger_change(paper_db, snapshots, config):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    assert engine.execute_buy(snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="ENTRY").ok
    config.paper.sell_failure_probability = 1.0
    ledger_before = count(db, "ledger")
    cash_before = cash(db)
    exit_time = FIXED_NOW + timedelta(minutes=3)
    result = engine.close_position(
        now=exit_time, exit_reason="TEST_FORCED_FAILURE",
        snapshot=at(good, exit_time, price=0.00030),
    )
    assert result.ok is False
    assert result.status == "BLOCKED"
    assert result.reason == "SIMULATED_SELL_FAILURE"
    assert engine.get_open_position() is not None
    assert count(db, "ledger") == ledger_before
    assert cash(db) == cash_before
    blocked = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert blocked["status"] == "BLOCKED"
    assert blocked["side"] == "SELL"
    assert engine.reconcile()["ok"] is True


def test_blocked_exit_for_thin_liquidity_keeps_position_open(paper_db, snapshots):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    assert engine.execute_buy(snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="ENTRY").ok
    exit_time = FIXED_NOW + timedelta(minutes=3)
    thin = clone(good)
    for field in thin.fields.values():
        field.observed_at = exit_time
    thin.fetched_at = exit_time
    thin.observed_at = exit_time
    thin.fields["liquidity_usd"].value = 100.0
    thin.fields["price_usd"].value = 0.00060
    cash_before = cash(db)
    ledger_before = count(db, "ledger")
    result = engine.close_position(now=exit_time, exit_reason="TEST_THIN_EXIT", snapshot=thin)
    assert result.status == "BLOCKED"
    assert result.reason == "EXIT_EXCEEDS_LIQUIDITY_LIMIT"
    assert engine.get_open_position() is not None
    assert cash(db) == cash_before
    assert count(db, "ledger") == ledger_before


def test_stale_or_missing_exit_quote_is_blocked_not_fabricated(paper_db, snapshots):
    db, engine = paper_db
    good = by_symbol(snapshots, "SYN-GOOD")
    assert engine.execute_buy(snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="ENTRY").ok
    cash_before = cash(db)
    ledger_before = count(db, "ledger")
    stale = clone(good)
    for field in stale.fields.values():
        field.observed_at = FIXED_NOW - timedelta(seconds=900)
    stale.fetched_at = FIXED_NOW
    stale.observed_at = FIXED_NOW
    result = engine.close_position(now=FIXED_NOW, exit_reason="TEST_STALE", snapshot=stale)
    assert result.status == "BLOCKED"
    assert result.reason == "EXIT_QUOTE_UNAVAILABLE"
    assert cash(db) == cash_before
    assert count(db, "ledger") == ledger_before
    assert engine.get_open_position() is not None


def test_cooldown_blocks_immediate_reentry(config, snapshots):
    config.paper.cooldown_seconds = 1800
    db = Database(":memory:")
    engine = PaperEngine(db, config)
    engine.ensure_portfolio(FIXED_NOW)
    good = by_symbol(snapshots, "SYN-GOOD")
    buy = engine.execute_buy(snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="ENTRY")
    assert buy.ok
    exit_time = FIXED_NOW + timedelta(minutes=2)
    assert engine.close_position(
        now=exit_time, exit_reason="TEST_EXIT", snapshot=at(good, exit_time, price=0.0006)
    ).ok
    cash_after_exit = cash(db)
    retry_time = exit_time + timedelta(seconds=30)
    result = engine.execute_buy(
        snapshot=at(good, retry_time), now=retry_time,
        requested_notional_usd=4.0, reason="RETRY",
    )
    assert result.ok is False
    assert result.reason == "COOLDOWN_ACTIVE"
    assert cash(db) == cash_after_exit
    assert engine.get_open_position() is None


def test_deterministic_buy_failure_does_not_spend_cash(paper_db, snapshots, config):
    db, engine = paper_db
    config.paper.buy_failure_probability = 1.0
    good = by_symbol(snapshots, "SYN-GOOD")
    result = engine.execute_buy(
        snapshot=good, now=FIXED_NOW, requested_notional_usd=6.0, reason="TEST_FAILED_BUY"
    )
    assert result.ok is False
    assert result.reason == "SIMULATED_BUY_FAILURE"
    assert cash(db) == 30.0
    assert count(db, "trades") == 0
    assert count(db, "ledger") == 1
    assert engine.reconcile()["ok"] is True
