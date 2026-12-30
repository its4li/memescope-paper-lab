from __future__ import annotations

from datetime import timedelta

import pytest

from memescope.risk import RiskEngine
from tests.helpers import FIXED_NOW, by_symbol, clone


@pytest.fixture
def engine(config):
    return RiskEngine(config)


@pytest.fixture
def good(snapshots):
    return by_symbol(snapshots, "SYN-GOOD")


def test_demo_scenarios_are_deterministic_and_auditable(config, snapshots):
    engine = RiskEngine(config)
    decisions = {snap.symbol: engine.assess(snap, FIXED_NOW) for snap in snapshots}

    assert decisions["SYN-GOOD"].label == "PAPER_BUY_CANDIDATE"
    assert decisions["SYN-GOOD"].score >= 65
    assert decisions["SYN-CONC"].label == "REJECT"
    assert "HOLDER_TOP10_ABOVE_LIMIT" in decisions["SYN-CONC"].reasons
    assert decisions["SYN-NEW"].label == "REJECT"
    assert "PAIR_TOO_NEW" in decisions["SYN-NEW"].reasons
    assert decisions["SYN-LP-UNK"].label == "HOLD_INSUFFICIENT_DATA"
    assert "LP_LOCK_NOT_VERIFIABLE" in decisions["SYN-LP-UNK"].reasons
    assert decisions["SYN-NOHOLDER"].label == "HOLD_INSUFFICIENT_DATA"
    assert "top10_holder_pct" in decisions["SYN-NOHOLDER"].missing_critical
    assert decisions["SYN-STALE"].label == "HOLD_INSUFFICIENT_DATA"
    assert "STALE_DATA" in decisions["SYN-STALE"].reasons
    assert decisions["SYN-WASH"].label == "REJECT"
    assert "REPEATED_WALLET_RATIO_HIGH" in decisions["SYN-WASH"].reasons
    assert decisions["SYN-RUG"].label == "REJECT"
    assert "MINT_AUTHORITY_ACTIVE" in decisions["SYN-RUG"].reasons
    assert decisions["SYN-LOW"].label == "REJECT"


def test_score_is_sum_of_weighted_breakdown(engine, good):
    decision = engine.assess(good, FIXED_NOW)
    assert abs(sum(item.points for item in decision.breakdown) - decision.score) < 1e-9
    assert all(0 <= item.points <= item.weight for item in decision.breakdown)
    assert all(item.weight >= 0 for item in decision.breakdown)
    assert decision.assessed_at == FIXED_NOW
    assert decision.synthetic is True


@pytest.mark.parametrize(
    "field_name",
    [
        "price_usd",
        "liquidity_usd",
        "volume_24h_usd",
        "pair_created_at",
        "mint_authority",
        "freeze_authority",
        "lp_lock_verifiable",
        "top10_holder_pct",
        "unique_wallets",
        "estimated_price_impact_pct",
        "buys_24h",
        "sells_24h",
        "wash_trade_repeat_ratio",
    ],
)
def test_every_missing_critical_field_fails_closed(engine, good, field_name):
    snapshot = clone(good)
    snapshot.fields.pop(field_name)
    decision = engine.assess(snapshot, FIXED_NOW)
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert field_name in decision.missing_critical
    assert "CRITICAL_FIELD_UNKNOWN" in decision.reasons


def test_pool_trader_aggregate_does_not_satisfy_unique_wallets_risk_input(engine, good):
    snapshot = clone(good)
    trader_field = snapshot.fields.pop("unique_wallets")
    snapshot.fields["unique_traders_h24"] = trader_field.model_copy(update={"value": 37})

    decision = engine.assess(snapshot, FIXED_NOW)
    wallet_factor = next(item for item in decision.breakdown if item.factor == "unique_wallets")

    assert snapshot.fields["unique_traders_h24"].verified is True
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert wallet_factor.status == "UNKNOWN"
    assert "UNIQUE_WALLETS_MISSING" in wallet_factor.reasons
    assert "unique_wallets" in decision.missing_critical


def test_unverified_critical_field_never_passes(engine, good):
    snapshot = clone(good)
    snapshot.fields["price_usd"].verified = False
    decision = engine.assess(snapshot, FIXED_NOW)
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert "price_usd" in decision.missing_critical
    assert "CRITICAL_price_usd_UNVERIFIED" in decision.reasons


def test_future_timestamp_fails_closed(engine, good):
    snapshot = clone(good)
    snapshot.fields["price_usd"].observed_at = FIXED_NOW + timedelta(seconds=120)
    snapshot.fetched_at = FIXED_NOW + timedelta(seconds=120)
    decision = engine.assess(snapshot, FIXED_NOW)
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert "price_usd" in decision.missing_critical
    assert "CRITICAL_price_usd_TIMESTAMP_IN_FUTURE" in decision.reasons


def test_stale_fields_are_not_treated_as_zero_risk(engine, good):
    snapshot = clone(good)
    for field in snapshot.fields.values():
        field.observed_at = FIXED_NOW - timedelta(seconds=600)
    decision = engine.assess(snapshot, FIXED_NOW)
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert "STALE_DATA" in decision.reasons
    assert len(decision.missing_critical) >= 5
    assert decision.score < 65


def test_threshold_change_can_reject_previously_good_token(config, good):
    config.scoring.maximum_top10_holder_pct = 20.0
    decision = RiskEngine(config).assess(good, FIXED_NOW)
    assert decision.label == "REJECT"
    assert "HOLDER_TOP10_ABOVE_LIMIT" in decision.reasons


def test_minimum_score_is_configurable(config, good):
    config.paper.min_score = 99.0
    decision = RiskEngine(config).assess(good, FIXED_NOW)
    assert decision.label == "REJECT"
    assert "SCORE_BELOW_MINIMUM" in decision.reasons


def test_weights_are_configurable(config, good):
    config.scoring.weights = {
        "authorities": 100.0,
        "liquidity_lock": 0.0,
        "holder_concentration": 0.0,
        "pool_depth_impact": 0.0,
        "pair_age": 0.0,
        "buy_sell_balance": 0.0,
        "unique_wallets": 0.0,
        "wash_volume": 0.0,
        "developer_history": 0.0,
    }
    decision = RiskEngine(config).assess(good, FIXED_NOW)
    assert decision.score == 100.0
    assert decision.label == "PAPER_BUY_CANDIDATE"
    authority = next(item for item in decision.breakdown if item.factor == "authorities")
    assert authority.weight == 100.0


def test_unverified_developer_link_is_not_treated_as_proof(engine, good):
    snapshot = clone(good)
    snapshot.fields.pop("creator_history_verified")
    snapshot.fields.pop("creator_link_verified")
    snapshot.fields.pop("creator_prior_rugs")
    decision = engine.assess(snapshot, FIXED_NOW)
    dev = next(item for item in decision.breakdown if item.factor == "developer_history")
    assert dev.status == "UNKNOWN"
    assert dev.points == 0
    assert "DEVELOPER_WALLET_HISTORY_UNVERIFIED" in dev.reasons
    assert "DEVELOPER_WALLET_PRIOR_RUG_EVIDENCE" not in decision.reasons
    assert decision.label == "PAPER_BUY_CANDIDATE"
    assert "creator" in " ".join(dev.suspicion).lower()


def test_wash_trade_is_labelled_as_heuristic_not_fact(engine, good, snapshots):
    decision = engine.assess(good, FIXED_NOW)
    wash = next(item for item in decision.breakdown if item.factor == "wash_volume")
    assert wash.status == "PASS"
    assert any("not proof" in text.lower() for text in wash.suspicion)
    heuristic = engine.assess(by_symbol(snapshots, "SYN-WASH"), FIXED_NOW)
    flagged = next(item for item in heuristic.breakdown if item.factor == "wash_volume")
    assert flagged.status == "FAIL"
    assert any("not proof" in text.lower() for text in flagged.suspicion)
    assert heuristic.label == "REJECT"



def _lp_factor(decision):
    return next(item for item in decision.breakdown if item.factor == "liquidity_lock")


@pytest.mark.parametrize(
    ("field_name", "expected_reason"),
    [
        ("lp_locked_usd", "LP_LOCKED_USD_MISSING"),
        ("lp_burned_usd", "LP_BURNED_USD_MISSING"),
    ],
)
def test_lp_lock_requires_both_locked_and_burned_amounts(engine, good, field_name, expected_reason):
    snapshot = clone(good)
    snapshot.fields.pop(field_name)
    decision = engine.assess(snapshot, FIXED_NOW)
    factor = _lp_factor(decision)
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert factor.status == "UNKNOWN"
    assert factor.points == 0
    assert expected_reason in decision.reasons
    assert field_name in decision.missing_critical
    assert factor.evidence[field_name] is None
    assert factor.evidence[f"{field_name}_status"] == "MISSING"
    assert "secured_ratio" not in factor.evidence


@pytest.mark.parametrize(
    ("field_name", "bad_value", "expected_reason"),
    [
        ("lp_locked_usd", "not-a-number", "LP_LOCKED_USD_INVALID"),
        ("lp_burned_usd", -1.0, "LP_BURNED_USD_INVALID"),
        ("lp_locked_usd", None, "LP_LOCKED_USD_MISSING"),
        ("lp_burned_usd", None, "LP_BURNED_USD_MISSING"),
    ],
)
def test_malformed_or_missing_lp_amounts_are_unknown_not_zero(
    engine, good, field_name, bad_value, expected_reason
):
    snapshot = clone(good)
    snapshot.fields[field_name].value = bad_value
    decision = engine.assess(snapshot, FIXED_NOW)
    factor = _lp_factor(decision)
    assert decision.label == "HOLD_INSUFFICIENT_DATA"
    assert factor.status == "UNKNOWN"
    assert expected_reason in decision.reasons
    assert factor.evidence[field_name] is None
    assert factor.evidence["lp_locked_usd"] is not None or field_name == "lp_locked_usd"
    assert factor.evidence["lp_burned_usd"] is not None or field_name == "lp_burned_usd"
    assert "secured_ratio" not in factor.evidence


def test_zero_lp_amounts_are_valid_present_values_and_fail_ratio(engine, good):
    snapshot = clone(good)
    snapshot.fields["lp_locked_usd"].value = 0.0
    snapshot.fields["lp_burned_usd"].value = 0.0
    decision = engine.assess(snapshot, FIXED_NOW)
    factor = _lp_factor(decision)
    assert factor.status == "FAIL"
    assert "LP_SECURED_BELOW_50_PCT" in decision.reasons
    assert factor.evidence["lp_locked_usd"] == 0.0
    assert factor.evidence["lp_burned_usd"] == 0.0
    assert factor.evidence["secured_ratio"] == 0.0
    assert decision.label == "REJECT"


@pytest.mark.parametrize(
    ("liquidity", "expected_status", "expected_reason"),
    [
        (0, "NON_POSITIVE", "LIQUIDITY_NON_POSITIVE"),
        ("bad", "INVALID", "LIQUIDITY_INVALID"),
        (None, "MISSING", "LIQUIDITY_MISSING"),
    ],
)
def test_zero_invalid_or_missing_liquidity_keeps_lp_ratio_unknown(
    engine, good, liquidity, expected_status, expected_reason
):
    snapshot = clone(good)
    if liquidity is None:
        snapshot.fields.pop("liquidity_usd")
    else:
        snapshot.fields["liquidity_usd"].value = liquidity
    decision = engine.assess(snapshot, FIXED_NOW)
    factor = _lp_factor(decision)
    expected_label = "REJECT" if liquidity == 0 else "HOLD_INSUFFICIENT_DATA"
    assert decision.label == expected_label
    assert factor.status == "UNKNOWN"
    assert "LP_RATIO_UNKNOWN" in factor.reasons
    assert expected_reason in factor.reasons or expected_reason in decision.reasons
    assert factor.evidence["liquidity_usd"] is None
    assert factor.evidence["liquidity_usd_status"] == expected_status
    assert "liquidity_usd" in decision.missing_critical
