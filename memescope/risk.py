from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from memescope.config import Config
from memescope.models import (
    FactorBreakdown,
    RiskDecision,
    TokenSnapshot,
    ensure_utc,
    parse_iso,
    to_iso,
)


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _unique(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


class RiskEngine:
    """Deterministic, inspectable risk scoring. No LLM or network access."""

    version = "1.0"
    # Unverified developer-wallet linkage is explicitly allowed to stay UNKNOWN:
    # it is never treated as proof and must not block an otherwise well-observed pair.
    NON_BLOCKING_UNKNOWN_FACTORS = {"developer_history"}

    def __init__(self, config: Config):
        self.config = config
        self.scoring = config.scoring
        self.weights = self.scoring.weights
        self.stale_after = config.app.stale_after_seconds

    def assess(
        self,
        snapshot: TokenSnapshot,
        assessed_at: datetime | None = None,
        *,
        snapshot_id: int | None = None,
    ) -> RiskDecision:
        now = ensure_utc(assessed_at or snapshot.fetched_at)
        critical_issues: dict[str, str] = {}

        for field_name in self.scoring.critical_fields:
            usable, issue = self._field_usable(snapshot, field_name, now)
            if not usable and issue:
                critical_issues[field_name] = issue

        factors: list[FactorBreakdown] = []
        builders = [
            self._authorities,
            self._liquidity_lock,
            self._holder_concentration,
            self._pool_depth_impact,
            self._pair_age,
            self._buy_sell_balance,
            self._unique_wallets,
            self._wash_volume,
            self._developer_history,
        ]
        for builder in builders:
            factor = builder(snapshot, now, critical_issues)
            weight = float(self.weights[factor.factor])
            factor.weight = weight
            factor.points = round(weight * factor.points, 2)
            factors.append(factor)

        score = round(min(100.0, max(0.0, sum(f.points for f in factors))), 2)
        blocking_unknown = [
            f.factor
            for f in factors
            if f.status == "UNKNOWN" and f.factor not in self.NON_BLOCKING_UNKNOWN_FACTORS
        ]
        reasons: list[str] = []
        for factor in factors:
            reasons.extend(factor.reasons)
        for field_name, issue in critical_issues.items():
            reasons.append(f"CRITICAL_{field_name}_{issue}")
        if any(issue == "STALE" for issue in critical_issues.values()):
            reasons.append("STALE_DATA")
        if critical_issues or blocking_unknown:
            reasons.append("CRITICAL_FIELD_UNKNOWN")

        hard_reject = any(f.status == "FAIL" for f in factors)
        if hard_reject:
            label = "REJECT"
        elif critical_issues or blocking_unknown:
            label = "HOLD_INSUFFICIENT_DATA"
        elif score < float(self.config.paper.min_score):
            label = "REJECT"
            reasons.append("SCORE_BELOW_MINIMUM")
        else:
            label = "PAPER_BUY_CANDIDATE"

        reasons = _unique(reasons)
        return RiskDecision(
            token_address=snapshot.token_address,
            pair_address=snapshot.pair_address,
            chain=snapshot.chain,
            symbol=snapshot.symbol,
            score=score,
            label=label,
            reasons=reasons,
            breakdown=factors,
            missing_critical=sorted(critical_issues),
            assessed_at=now,
            data_age_seconds=snapshot.data_age_seconds(now),
            synthetic=snapshot.synthetic,
            snapshot_id=snapshot_id,
            rules_version=self.version,
        )

    # ---- field helpers -------------------------------------------------

    def _field_usable(self, snapshot: TokenSnapshot, field_name: str, now: datetime) -> tuple[bool, str | None]:
        return snapshot.field_is_usable(
            field_name,
            now,
            self.stale_after,
            expected_chain=snapshot.chain,
            expected_token_address=snapshot.token_address,
            expected_pair_address=snapshot.pair_address,
        )

    def _read(
        self,
        snapshot: TokenSnapshot,
        field_name: str,
        now: datetime,
        *,
        critical: bool,
        issues: dict[str, str],
    ) -> tuple[bool, Any, str | None]:
        usable, issue = self._field_usable(snapshot, field_name, now)
        if not usable:
            if critical and issue:
                issues.setdefault(field_name, issue)
            return False, None, issue
        return True, snapshot.fields[field_name].value, None

    @staticmethod
    def _unknown(
        factor: str,
        reasons: list[str],
        *,
        observed: list[str] | None = None,
        suspicion: list[str] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> FactorBreakdown:
        return FactorBreakdown(
            factor=factor,
            weight=0,
            points=0,
            status="UNKNOWN",
            observed=observed or [],
            suspicion=suspicion or [],
            reasons=reasons,
            evidence=evidence or {},
        )

    # ---- individual deterministic factors ------------------------------

    def _authorities(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        reasons: list[str] = []
        evidence: dict[str, Any] = {}
        values: dict[str, str] = {}
        unknown = False
        for field_name, code in (("mint_authority", "MINT_AUTHORITY"), ("freeze_authority", "FREEZE_AUTHORITY")):
            ok, raw, issue = self._read(snapshot, field_name, now, critical=True, issues=issues)
            if not ok:
                unknown = True
                reasons.append(f"{code}_{issue or 'UNKNOWN'}")
                continue
            normalized = str(raw).strip().lower() if isinstance(raw, str) else ""
            if normalized not in {"revoked", "active"}:
                unknown = True
                issues.setdefault(field_name, "INVALID")
                reasons.append(f"{code}_INVALID")
                continue
            values[field_name] = normalized
            evidence[field_name] = normalized
        if unknown:
            return self._unknown("authorities", _unique(reasons), evidence=evidence)

        active = [name for name, value in values.items() if value == "active"]
        if active:
            for name in active:
                reasons.append("MINT_AUTHORITY_ACTIVE" if name == "mint_authority" else "FREEZE_AUTHORITY_ACTIVE")
            return FactorBreakdown(
                factor="authorities",
                weight=0,
                points=0,
                status="FAIL",
                observed=["Observed authority state from the configured data source."],
                suspicion=[],
                reasons=reasons,
                evidence=evidence,
            )
        reasons.append("AUTHORITIES_REVOKED")
        return FactorBreakdown(
            factor="authorities",
            weight=0,
            points=1.0,
            status="PASS",
            observed=["Mint and freeze authorities are observed as revoked."],
            suspicion=[],
            reasons=reasons,
            evidence=evidence,
        )

    def _liquidity_lock(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        ok, verifiable, issue = self._read(snapshot, "lp_lock_verifiable", now, critical=True, issues=issues)
        if not ok:
            return self._unknown("liquidity_lock", [f"LP_LOCK_VERIFIABLE_{issue or 'UNKNOWN'}"])
        evidence: dict[str, Any] = {"verifiable": verifiable is True}
        if verifiable is not True:
            issues.setdefault("lp_lock_verifiable", "UNVERIFIABLE")
            return self._unknown(
                "liquidity_lock",
                ["LP_LOCK_NOT_VERIFIABLE"],
                evidence=evidence,
            )

        ok_locked, locked_raw, locked_issue = self._read(
            snapshot, "lp_locked_usd", now, critical=False, issues=issues
        )
        ok_burned, burned_raw, burned_issue = self._read(
            snapshot, "lp_burned_usd", now, critical=False, issues=issues
        )
        locked = _finite(locked_raw) if ok_locked else None
        burned = _finite(burned_raw) if ok_burned else None
        amount_reasons: list[str] = []
        if not ok_locked or locked is None or locked < 0:
            issue = locked_issue or ("INVALID" if ok_locked else "MISSING")
            issues.setdefault("lp_locked_usd", issue)
            amount_reasons.append(f"LP_LOCKED_USD_{issue}")
            evidence["lp_locked_usd"] = None
            evidence["lp_locked_usd_status"] = issue
        else:
            evidence["lp_locked_usd"] = locked
            evidence["lp_locked_usd_status"] = "OK"
        if not ok_burned or burned is None or burned < 0:
            issue = burned_issue or ("INVALID" if ok_burned else "MISSING")
            issues.setdefault("lp_burned_usd", issue)
            amount_reasons.append(f"LP_BURNED_USD_{issue}")
            evidence["lp_burned_usd"] = None
            evidence["lp_burned_usd_status"] = issue
        else:
            evidence["lp_burned_usd"] = burned
            evidence["lp_burned_usd_status"] = "OK"
        if amount_reasons:
            evidence["amount_issues"] = list(amount_reasons)
            observed = [
                f"{label}: {evidence[label + '_status']}"
                for label in ("lp_locked_usd", "lp_burned_usd")
                if evidence.get(label + "_status") != "OK"
            ]
            return self._unknown(
                "liquidity_lock", amount_reasons, observed=observed, evidence=evidence
            )
        assert locked is not None and burned is not None

        ok_liq, liq_raw, liq_issue = self._read(snapshot, "liquidity_usd", now, critical=True, issues=issues)
        liquidity = _finite(liq_raw) if ok_liq else None
        if not ok_liq or liquidity is None or liquidity <= 0:
            issue = liq_issue or ("NON_POSITIVE" if liquidity is not None else ("INVALID" if ok_liq else "MISSING"))
            if ok_liq and liquidity is None:
                issue = "INVALID"
            issues.setdefault("liquidity_usd", issue)
            evidence["liquidity_usd"] = None
            evidence["liquidity_usd_status"] = issue
            evidence["liquidity_issues"] = ["LP_RATIO_UNKNOWN", f"LIQUIDITY_{issue}"]
            return self._unknown(
                "liquidity_lock",
                ["LP_RATIO_UNKNOWN", f"LIQUIDITY_{issue}"],
                observed=[f"liquidity_usd: {issue}"],
                evidence=evidence,
            )
        evidence["liquidity_usd"] = liquidity
        evidence["liquidity_usd_status"] = "OK"

        secured = locked + burned
        ratio = min(1.0, secured / liquidity)
        evidence.update(
            {
                "lp_locked_usd": locked,
                "lp_burned_usd": burned,
                "liquidity_usd": liquidity,
                "secured_ratio": round(ratio, 6),
            }
        )
        if ratio >= 0.8:
            return FactorBreakdown(
                factor="liquidity_lock", weight=0, points=1.0, status="PASS",
                observed=[f"Verifiable LP lock/burn covers {ratio:.1%} of observed liquidity."],
                suspicion=[], reasons=["LP_SECURITY_VERIFIED"], evidence=evidence,
            )
        if ratio >= 0.5:
            return FactorBreakdown(
                factor="liquidity_lock", weight=0, points=2 / 3, status="WARN",
                observed=[f"Verifiable LP lock/burn covers {ratio:.1%} of observed liquidity."],
                suspicion=[], reasons=["LP_SECURED_BELOW_80_PCT"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="liquidity_lock", weight=0, points=0.0, status="FAIL",
            observed=[f"Verifiable LP lock/burn covers only {ratio:.1%} of observed liquidity."],
            suspicion=[], reasons=["LP_SECURED_BELOW_50_PCT"], evidence=evidence,
        )

    def _holder_concentration(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        ok, raw, issue = self._read(snapshot, "top10_holder_pct", now, critical=True, issues=issues)
        if not ok:
            return self._unknown("holder_concentration", [f"TOP10_HOLDERS_{issue or 'UNKNOWN'}"])
        top10 = _finite(raw)
        if top10 is None or top10 < 0 or top10 > 100:
            issues.setdefault("top10_holder_pct", "INVALID")
            return self._unknown("holder_concentration", ["TOP10_HOLDERS_INVALID"])

        top1: float | None = None
        ok_top1, top1_raw, _ = self._read(snapshot, "top1_holder_pct", now, critical=False, issues=issues)
        if ok_top1:
            top1 = _finite(top1_raw)
            if top1 is not None and (top1 < 0 or top1 > 100):
                top1 = None

        evidence: dict[str, Any] = {
            "top10_pct": top10,
            "top1_pct": top1,
            "max_top10_pct": self.scoring.maximum_top10_holder_pct,
            "max_top1_pct": self.scoring.maximum_single_holder_pct,
        }
        reasons: list[str] = []
        if top10 > self.scoring.maximum_top10_holder_pct:
            reasons.append("HOLDER_TOP10_ABOVE_LIMIT")
        if top1 is not None and top1 > self.scoring.maximum_single_holder_pct:
            reasons.append("HOLDER_TOP1_ABOVE_LIMIT")
        if reasons:
            return FactorBreakdown(
                factor="holder_concentration", weight=0, points=0.0, status="FAIL",
                observed=[f"Observed top-10 holder share is {top10:.2f}%."],
                suspicion=[], reasons=reasons, evidence=evidence,
            )
        warn_limit = self.scoring.maximum_top10_holder_pct * 0.6
        if top10 <= warn_limit:
            return FactorBreakdown(
                factor="holder_concentration", weight=0, points=1.0, status="PASS",
                observed=[f"Observed top-10 holder share is {top10:.2f}%."],
                suspicion=[], reasons=["HOLDER_CONCENTRATION_WITHIN_LIMIT"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="holder_concentration", weight=0, points=8 / 15, status="WARN",
            observed=[f"Observed top-10 holder share is {top10:.2f}%."],
            suspicion=["Concentration is elevated relative to the configurable demo band."],
            reasons=["HOLDER_TOP10_ELEVATED"], evidence=evidence,
        )

    def _pool_depth_impact(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        ok_liq, liq_raw, liq_issue = self._read(snapshot, "liquidity_usd", now, critical=True, issues=issues)
        ok_imp, imp_raw, imp_issue = self._read(
            snapshot, "estimated_price_impact_pct", now, critical=True, issues=issues
        )
        if not ok_liq or not ok_imp:
            reasons = []
            if not ok_liq:
                reasons.append(f"LIQUIDITY_{liq_issue or 'UNKNOWN'}")
            if not ok_imp:
                reasons.append(f"PRICE_IMPACT_{imp_issue or 'UNKNOWN'}")
            return self._unknown("pool_depth_impact", reasons)
        liquidity = _finite(liq_raw)
        impact = _finite(imp_raw)
        if liquidity is None or impact is None or liquidity < 0 or impact < 0:
            bad = "liquidity_usd" if liquidity is None or liquidity < 0 else "estimated_price_impact_pct"
            issues.setdefault(bad, "INVALID")
            return self._unknown("pool_depth_impact", ["POOL_DATA_INVALID"])
        evidence = {
            "liquidity_usd": liquidity,
            "min_liquidity_usd": self.scoring.minimum_liquidity_usd,
            "estimated_price_impact_pct": impact,
            "max_price_impact_pct": self.scoring.maximum_price_impact_pct,
        }
        reasons: list[str] = []
        if liquidity < self.scoring.minimum_liquidity_usd:
            reasons.append("LIQUIDITY_BELOW_MINIMUM")
        if impact > self.scoring.maximum_price_impact_pct:
            reasons.append("PRICE_IMPACT_ABOVE_MAXIMUM")
        if reasons:
            return FactorBreakdown(
                factor="pool_depth_impact", weight=0, points=0.0, status="FAIL",
                observed=[f"Liquidity ${liquidity:,.0f}; estimated $1k impact {impact:.2f}%."],
                suspicion=[], reasons=reasons, evidence=evidence,
            )
        near_edge = (
            liquidity < self.scoring.minimum_liquidity_usd * 1.25
            or impact > self.scoring.maximum_price_impact_pct * 0.75
        )
        if near_edge:
            return FactorBreakdown(
                factor="pool_depth_impact", weight=0, points=2 / 3, status="WARN",
                observed=[f"Liquidity ${liquidity:,.0f}; estimated $1k impact {impact:.2f}%."],
                suspicion=[], reasons=["POOL_NEAR_CONFIGURED_EDGE"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="pool_depth_impact", weight=0, points=1.0, status="PASS",
            observed=[f"Liquidity ${liquidity:,.0f}; estimated $1k impact {impact:.2f}%."],
            suspicion=[], reasons=["POOL_DEPTH_WITHIN_LIMITS"], evidence=evidence,
        )

    def _pair_age(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        ok, raw, issue = self._read(snapshot, "pair_created_at", now, critical=True, issues=issues)
        if not ok:
            return self._unknown("pair_age", [f"PAIR_CREATED_AT_{issue or 'UNKNOWN'}"])
        try:
            created = parse_iso(str(raw))
        except (TypeError, ValueError):
            created = None
        if created is None:
            issues.setdefault("pair_created_at", "INVALID")
            return self._unknown("pair_age", ["PAIR_CREATED_AT_INVALID"])
        age = (now - created).total_seconds()
        if age < -60:
            issues.setdefault("pair_created_at", "TIMESTAMP_IN_FUTURE")
            return self._unknown("pair_age", ["PAIR_CREATED_AT_IN_FUTURE"])
        age = max(0, int(age))
        evidence = {
            "pair_created_at": to_iso(created),
            "pair_age_seconds": age,
            "min_age_seconds": self.scoring.minimum_pair_age_seconds,
            "max_age_seconds": self.scoring.maximum_pair_age_seconds,
        }
        if age < self.scoring.minimum_pair_age_seconds:
            return FactorBreakdown(
                factor="pair_age", weight=0, points=0.0, status="FAIL",
                observed=[f"Pair age is {age} seconds."],
                suspicion=[], reasons=["PAIR_TOO_NEW"], evidence=evidence,
            )
        if age > self.scoring.maximum_pair_age_seconds:
            return FactorBreakdown(
                factor="pair_age", weight=0, points=0.5, status="WARN",
                observed=[f"Pair age is {age} seconds."],
                suspicion=[], reasons=["PAIR_OLDER_THAN_SCAN_WINDOW"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="pair_age", weight=0, points=1.0, status="PASS",
            observed=[f"Pair age is {age} seconds."],
            suspicion=[], reasons=["PAIR_AGE_WITHIN_WINDOW"], evidence=evidence,
        )

    def _buy_sell_balance(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        ok_b, buys_raw, b_issue = self._read(snapshot, "buys_24h", now, critical=True, issues=issues)
        ok_s, sells_raw, s_issue = self._read(snapshot, "sells_24h", now, critical=True, issues=issues)
        if not ok_b or not ok_s:
            reasons = []
            if not ok_b:
                reasons.append(f"BUYS_{b_issue or 'UNKNOWN'}")
            if not ok_s:
                reasons.append(f"SELLS_{s_issue or 'UNKNOWN'}")
            return self._unknown("buy_sell_balance", reasons)
        buys = _finite(buys_raw)
        sells = _finite(sells_raw)
        if buys is None or sells is None or buys < 0 or sells < 0 or buys != int(buys) or sells != int(sells):
            bad = "buys_24h" if buys is None or buys < 0 else "sells_24h"
            issues.setdefault(bad, "INVALID")
            return self._unknown("buy_sell_balance", ["TRADE_COUNT_INVALID"])
        if buys + sells == 0:
            return FactorBreakdown(
                factor="buy_sell_balance", weight=0, points=0.0, status="FAIL",
                observed=["No buys or sells were observed in the 24h window."],
                suspicion=[], reasons=["NO_OBSERVED_TRADES"],
                evidence={"buys_24h": buys, "sells_24h": sells, "ratio": None},
            )
        ratio = buys / sells if sells > 0 else float("inf")
        evidence = {
            "buys_24h": buys,
            "sells_24h": sells,
            "buy_sell_ratio": None if math.isinf(ratio) else round(ratio, 6),
            "min_ratio": self.scoring.minimum_buy_sell_ratio,
            "max_ratio": self.scoring.maximum_buy_sell_ratio,
        }
        if ratio < self.scoring.minimum_buy_sell_ratio or ratio > self.scoring.maximum_buy_sell_ratio:
            return FactorBreakdown(
                factor="buy_sell_balance", weight=0, points=0.0, status="FAIL",
                observed=[f"Observed buys={int(buys)}, sells={int(sells)}."],
                suspicion=[], reasons=["BUY_SELL_IMBALANCE"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="buy_sell_balance", weight=0, points=1.0, status="PASS",
            observed=[f"Observed buys={int(buys)}, sells={int(sells)}; ratio {ratio:.2f}."],
            suspicion=[], reasons=["BUY_SELL_BALANCE_WITHIN_LIMITS"], evidence=evidence,
        )

    def _unique_wallets(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        # This factor requires an address-level unique_wallets count. In particular,
        # do not substitute a pool-level unique_traders_h24 provider aggregate.
        ok_u, unique_raw, u_issue = self._read(snapshot, "unique_wallets", now, critical=True, issues=issues)
        ok_b, buys_raw, b_issue = self._read(snapshot, "buys_24h", now, critical=True, issues=issues)
        ok_s, sells_raw, s_issue = self._read(snapshot, "sells_24h", now, critical=True, issues=issues)
        if not ok_u or not ok_b or not ok_s:
            reasons = []
            if not ok_u:
                reasons.append(f"UNIQUE_WALLETS_{u_issue or 'UNKNOWN'}")
            if not ok_b:
                reasons.append(f"BUYS_{b_issue or 'UNKNOWN'}")
            if not ok_s:
                reasons.append(f"SELLS_{s_issue or 'UNKNOWN'}")
            return self._unknown("unique_wallets", reasons)
        unique = _finite(unique_raw)
        buys = _finite(buys_raw)
        sells = _finite(sells_raw)
        if (
            unique is None or buys is None or sells is None
            or unique < 0 or buys < 0 or sells < 0
            or unique != int(unique) or buys != int(buys) or sells != int(sells)
        ):
            issues.setdefault("unique_wallets", "INVALID")
            return self._unknown("unique_wallets", ["WALLET_ACTIVITY_INVALID"])
        total_txns = buys + sells
        ratio = unique / total_txns if total_txns > 0 else 0.0
        evidence = {
            "unique_wallets": unique,
            "total_txns": total_txns,
            "wallet_txn_ratio": round(ratio, 6),
            "min_unique_wallets": self.scoring.minimum_unique_wallets,
            "min_wallet_txn_ratio": self.scoring.minimum_wallet_txn_ratio,
        }
        if unique < self.scoring.minimum_unique_wallets or ratio < self.scoring.minimum_wallet_txn_ratio:
            return FactorBreakdown(
                factor="unique_wallets", weight=0, points=0.0, status="FAIL",
                observed=[f"Observed unique wallets={int(unique)} across {int(total_txns)} transactions."],
                suspicion=[], reasons=["UNIQUE_WALLET_ACTIVITY_LOW"], evidence=evidence,
            )
        if unique < self.scoring.minimum_unique_wallets * 1.25 or ratio < self.scoring.minimum_wallet_txn_ratio * 1.25:
            return FactorBreakdown(
                factor="unique_wallets", weight=0, points=3 / 7, status="WARN",
                observed=[f"Observed unique wallets={int(unique)} across {int(total_txns)} transactions."],
                suspicion=["Wallet participation is close to the configured demo boundary."],
                reasons=["UNIQUE_WALLET_ACTIVITY_NEAR_EDGE"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="unique_wallets", weight=0, points=1.0, status="PASS",
            observed=[f"Observed unique wallets={int(unique)} across {int(total_txns)} transactions."],
            suspicion=[], reasons=["UNIQUE_WALLET_ACTIVITY_WITHIN_LIMITS"], evidence=evidence,
        )

    def _wash_volume(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        ok_r, repeat_raw, r_issue = self._read(
            snapshot, "wash_trade_repeat_ratio", now, critical=True, issues=issues
        )
        ok_v, volume_raw, v_issue = self._read(snapshot, "volume_24h_usd", now, critical=True, issues=issues)
        ok_l, liq_raw, l_issue = self._read(snapshot, "liquidity_usd", now, critical=True, issues=issues)
        if not ok_r or not ok_v or not ok_l:
            reasons = []
            if not ok_r:
                reasons.append(f"WASH_REPEAT_RATIO_{r_issue or 'UNKNOWN'}")
            if not ok_v:
                reasons.append(f"VOLUME_{v_issue or 'UNKNOWN'}")
            if not ok_l:
                reasons.append(f"LIQUIDITY_{l_issue or 'UNKNOWN'}")
            return self._unknown("wash_volume", reasons)
        repeat = _finite(repeat_raw)
        volume = _finite(volume_raw)
        liquidity = _finite(liq_raw)
        if repeat is None or volume is None or liquidity is None or repeat < 0 or repeat > 1 or volume < 0 or liquidity <= 0:
            bad = "wash_trade_repeat_ratio" if repeat is None or repeat < 0 or repeat > 1 else "volume_24h_usd"
            issues.setdefault(bad, "INVALID")
            return self._unknown("wash_volume", ["WASH_VOLUME_DATA_INVALID"])
        volume_to_liquidity = volume / liquidity
        evidence = {
            "repeat_ratio": repeat,
            "wash_trade_repeat_ratio": self.scoring.wash_trade_repeat_ratio,
            "volume_to_liquidity_ratio": round(volume_to_liquidity, 6),
            "max_volume_to_liquidity_ratio": self.scoring.maximum_volume_to_liquidity_ratio,
        }
        heuristic_note = "Heuristic suspicion only; repeated wallets are not proof of wash trading."
        if repeat > self.scoring.wash_trade_repeat_ratio or volume_to_liquidity > self.scoring.maximum_volume_to_liquidity_ratio:
            reasons = []
            if repeat > self.scoring.wash_trade_repeat_ratio:
                reasons.append("REPEATED_WALLET_RATIO_HIGH")
            if volume_to_liquidity > self.scoring.maximum_volume_to_liquidity_ratio:
                reasons.append("VOLUME_TO_LIQUIDITY_HIGH")
            return FactorBreakdown(
                factor="wash_volume", weight=0, points=0.0, status="FAIL",
                observed=[f"Repeat-wallet ratio={repeat:.2f}; volume/liquidity={volume_to_liquidity:.2f}."],
                suspicion=[heuristic_note], reasons=reasons, evidence=evidence,
            )
        if repeat > self.scoring.wash_trade_repeat_ratio * 0.75 or volume_to_liquidity > self.scoring.maximum_volume_to_liquidity_ratio * 0.65:
            return FactorBreakdown(
                factor="wash_volume", weight=0, points=0.5, status="WARN",
                observed=[f"Repeat-wallet ratio={repeat:.2f}; volume/liquidity={volume_to_liquidity:.2f}."],
                suspicion=[heuristic_note], reasons=["WASH_HEURISTIC_ELEVATED"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="wash_volume", weight=0, points=1.0, status="PASS",
            observed=[f"Repeat-wallet ratio={repeat:.2f}; volume/liquidity={volume_to_liquidity:.2f}."],
            suspicion=[heuristic_note], reasons=["WASH_HEURISTIC_WITHIN_LIMITS"], evidence=evidence,
        )

    def _developer_history(
        self, snapshot: TokenSnapshot, now: datetime, issues: dict[str, str]
    ) -> FactorBreakdown:
        # This factor is deliberately non-critical: unverified links are never treated as proof.
        ok_hist, hist_raw, _ = self._read(
            snapshot, "creator_history_verified", now, critical=False, issues=issues
        )
        ok_link, link_raw, _ = self._read(
            snapshot, "creator_link_verified", now, critical=False, issues=issues
        )
        ok_rugs, rugs_raw, _ = self._read(
            snapshot, "creator_prior_rugs", now, critical=False, issues=issues
        )
        evidence: dict[str, Any] = {
            "history_verified": bool(ok_hist and hist_raw is True),
            "link_verified": bool(ok_link and link_raw is True),
            "prior_rugs": None,
            "max_prior_rugs": self.scoring.max_dev_wallet_history,
        }
        if not ok_hist or not ok_link or not ok_rugs or hist_raw is not True or link_raw is not True:
            return self._unknown(
                "developer_history",
                ["DEVELOPER_WALLET_HISTORY_UNVERIFIED"],
                suspicion=["No claim is made that the creator wallet is the developer wallet without verified linkage."],
                evidence=evidence,
            )
        rugs = _finite(rugs_raw)
        if rugs is None or rugs < 0 or rugs != int(rugs):
            return self._unknown("developer_history", ["DEVELOPER_WALLET_HISTORY_INVALID"], evidence=evidence)
        evidence["prior_rugs"] = int(rugs)
        if int(rugs) > self.scoring.max_dev_wallet_history:
            return FactorBreakdown(
                factor="developer_history", weight=0, points=0.0, status="FAIL",
                observed=[f"Verified provider evidence reports {int(rugs)} prior rug event(s)."],
                suspicion=["Historical evidence is a risk signal, not a prediction of future behavior."],
                reasons=["DEVELOPER_WALLET_PRIOR_RUG_EVIDENCE"], evidence=evidence,
            )
        return FactorBreakdown(
            factor="developer_history", weight=0, points=1.0, status="PASS",
            observed=[f"Verified provider evidence reports {int(rugs)} prior rug event(s)."],
            suspicion=["This does not establish that the token is safe."],
            reasons=["DEVELOPER_WALLET_HISTORY_VERIFIED_CLEAN"], evidence=evidence,
        )
