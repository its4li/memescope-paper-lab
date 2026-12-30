from __future__ import annotations

import hashlib
import math
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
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
from memescope.providers.quote import (
    MAX_QUOTE_FEE_BPS,
    QUOTE_PROVIDER_LABEL,
    USDC_DECIMALS,
    USDC_MINT,
    QuoteFetchResult,
    ReadOnlyQuoteProvider,
)

MONEY_STEP = Decimal("0.00000001")
PRICE_STEP = Decimal("0.0000000001")
QTY_STEP = Decimal("0.000000000001")
TOLERANCE = Decimal("0.000001")
LATENCY_ADVERSE_BPS_PER_SECOND = Decimal("5")
LIQUIDITY_PENALTY_FACTOR = Decimal("5")
SIMULATION_LABEL = "SIMULATED_PAPER"
FILL_SIMULATION_LABEL = "SIMULATED_PAPER_FILL"
PNL_SIMULATION_LABEL = "SIMULATED_PAPER_PNL"
QUOTE_FEE_MODEL_SOURCE = "QUOTE_REPORTED_TOTAL_FEE_BPS_ESTIMATE"
CONFIGURED_FEE_MODEL_SOURCE = "CONFIGURED_DEMO_FEE_BPS"
CONFIGURED_FEE_FALLBACK_SOURCE = "CONFIGURED_DEMO_FALLBACK"
RISK_IMPACT_NOTIONAL_USD = Decimal("1000")
FEE_MODEL_NOTE = (
    "Paper estimate only: the quote reports total feeBps and feeMint, and quote amounts already "
    "reflect the quoted swap fee; do not deduct feeBps a second time. feeMint and platform-fee "
    "amount are retained when reported. Missing feeBps uses an additive configured demo fallback "
    "with possible overlap with unreported quote fees. Quote-reported network fees remain in lamports and are not priced into USD "
    "PnL; no transaction was executed or settled."
)
PAPER_COST_SCOPE = {
    "status": "PARTIAL_ESTIMATE_NOT_ALL_IN",
    "swap_fee": "quote-implied; feeBps is not separately debited",
    "slippage": "configured demo execution buffer; uncalibrated against fills",
    "network_costs": "lamport evidence retained when present; USD value unavailable and excluded",
    "real_fill_reconciliation": "unavailable; quote-only paper simulation",
}
_QUOTE_URL_RE = re.compile(r"https?://[^\s\"'<>()\[\],;]+", re.IGNORECASE)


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
            "simulated": True,
            "execution_label": SIMULATION_LABEL,
            "fill_label": FILL_SIMULATION_LABEL,
            "pnl_label": PNL_SIMULATION_LABEL,
        }


class PaperEngine:
    """The only execution path in the application: a deterministic paper simulator."""

    def __init__(
        self,
        db: Database,
        config: Config,
        *,
        quote_source: Any | None = None,
        require_live_quotes: bool | None = None,
    ):
        self.db = db
        self.config = config
        self.cfg = config.paper
        self.stale_after = config.app.stale_after_seconds
        self.quote_source = quote_source
        if require_live_quotes is None:
            self.require_live_quotes = bool(
                getattr(config, "live_paper", None)
                and config.live_paper.enabled
            ) or quote_source is not None
        else:
            self.require_live_quotes = bool(require_live_quotes)
        if (
            self.quote_source is None
            and self.require_live_quotes
            and getattr(config, "quote", None)
            and config.quote.enabled
        ):
            self.quote_source = ReadOnlyQuoteProvider(config.quote)

    def set_quote_source(
        self, quote_source: Any | None, *, require_live_quotes: bool | None = None
    ) -> None:
        self.quote_source = quote_source
        if require_live_quotes is not None:
            self.require_live_quotes = bool(require_live_quotes)
        elif quote_source is not None:
            self.require_live_quotes = True

    # ---- idempotency and simulation provenance ------------------------

    @staticmethod
    def _quote_error_text(value: Any, *, limit: int = 180) -> str:
        text = _QUOTE_URL_RE.sub(QUOTE_PROVIDER_LABEL, str(value or ""))
        return " ".join(text.split())[:limit]

    @staticmethod
    def _safe_quote_label(value: Any) -> str:
        text = str(value or "").strip()
        if text in {QUOTE_PROVIDER_LABEL, "quote_disabled"}:
            return text
        if text and len(text) <= 40 and all(char.isalnum() or char in "_-" for char in text):
            return text
        return QUOTE_PROVIDER_LABEL

    @staticmethod
    def _signal_reasons(reason: str, signal_reasons: list[str] | None) -> list[str]:
        reasons = [str(item) for item in (signal_reasons or []) if str(item).strip()]
        if not reasons:
            reasons = [reason]
        deduped: list[str] = []
        for item in reasons:
            if item not in deduped:
                deduped.append(item[:120])
        return deduped

    @staticmethod
    def _snapshot_ref(snapshot: TokenSnapshot | None, snapshot_id: int | None) -> str:
        if snapshot_id is not None:
            return f"snapshot:{int(snapshot_id)}"
        if snapshot is not None:
            return f"observed:{to_iso(snapshot.observed_at)}"
        return "NO_SNAPSHOT"

    def _buy_signal_key(
        self,
        *,
        snapshot: TokenSnapshot,
        snapshot_id: int | None,
        assessment_id: int | None,
        reason: str,
        requested: Any,
    ) -> str:
        raw = "|".join(
            [
                "BUY",
                snapshot.chain,
                snapshot.token_address,
                snapshot.pair_address,
                self._snapshot_ref(snapshot, snapshot_id),
                f"assessment:{assessment_id if assessment_id is not None else 'NONE'}",
                f"reason:{reason}",
                f"notional:{requested}",
            ]
        )
        return "buy:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _sell_signal_key(
        self,
        *,
        trade_id: int,
        snapshot: TokenSnapshot | None,
        snapshot_id: int | None,
        assessment_id: int | None,
        exit_reason: str,
        quantity_value: Decimal,
        position: dict[str, Any],
    ) -> str:
        raw = "|".join(
            [
                "SELL",
                str(int(trade_id)),
                str(position.get("chain") or ""),
                str(position.get("token_address") or ""),
                str(position.get("pair_address") or ""),
                self._snapshot_ref(snapshot, snapshot_id),
                f"assessment:{assessment_id if assessment_id is not None else 'NONE'}",
                f"exit:{exit_reason}",
                f"qty:{quantity_value}",
            ]
        )
        return "sell:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _existing_order_for_signal(self, signal_key: str | None) -> Any | None:
        if not signal_key:
            return None
        return self.db.fetchone(
            "SELECT * FROM orders WHERE signal_key = ? ORDER BY id ASC LIMIT 1",
            (signal_key,),
        )

    @staticmethod
    def _result_from_existing_order(row: Any) -> ExecutionResult:
        status = str(row["status"])
        return ExecutionResult(
            ok=status in {"FILLED", "PARTIAL"},
            status=status,
            reason=str(row["reason"]),
            order_id=int(row["id"]),
            trade_id=int(row["trade_id"]) if row["trade_id"] is not None else None,
            detail="IDEMPOTENT_REPLAY_EXISTING_ORDER",
        )

    @staticmethod
    def _simulation_labels(*, fill_result: str = "UNFILLED", quote_status: str = "UNKNOWN") -> dict[str, Any]:
        return {
            "simulated": True,
            "execution_label": SIMULATION_LABEL,
            "fill_label": FILL_SIMULATION_LABEL,
            "pnl_label": PNL_SIMULATION_LABEL,
            "fill_result": fill_result,
            "quote_status": quote_status,
        }

    def _resolve_token_decimals(
        self,
        snapshot: TokenSnapshot | None,
        *,
        chain: str,
        token_address: str,
        pair_address: str,
    ) -> int | None:
        def from_snapshot(candidate: TokenSnapshot | None) -> int | None:
            if candidate is None:
                return None
            for name in ("base_token_decimals", "token_decimals", "decimals"):
                field = candidate.fields.get(name)
                if field is None or field.verified is not True:
                    continue
                if field.chain is not None and field.chain != chain:
                    continue
                if field.token_address is not None and field.token_address != token_address:
                    continue
                if field.pair_address is not None and field.pair_address != pair_address:
                    continue
                value = field.value
                if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 255:
                    return value
            return None

        value = from_snapshot(snapshot)
        if value is not None:
            return value
        row = self.db.fetchone(
            """
            SELECT payload_json FROM snapshots
            WHERE chain = ? AND token_address = ? AND pair_address = ?
            ORDER BY id DESC LIMIT 1
            """,
            (chain, token_address, pair_address),
        )
        if row is None:
            return None
        try:
            stored = TokenSnapshot.model_validate(json_loads(row["payload_json"], {}))
        except Exception:
            return None
        return from_snapshot(stored)

    def _snapshot_liquidity(
        self,
        snapshot: TokenSnapshot,
        now: datetime,
        *,
        expected_chain: str | None = None,
        expected_token_address: str | None = None,
        expected_pair_address: str | None = None,
    ) -> tuple[Decimal | None, str | None]:
        expected_chain = expected_chain or snapshot.chain
        expected_token_address = expected_token_address or snapshot.token_address
        expected_pair_address = expected_pair_address or snapshot.pair_address
        if snapshot.chain != expected_chain:
            return None, "CHAIN_MISMATCH"
        if snapshot.token_address != expected_token_address:
            return None, "TOKEN_MISMATCH"
        if snapshot.pair_address != expected_pair_address:
            return None, "PAIR_MISMATCH"
        ok_l, issue_l = snapshot.field_is_usable(
            "liquidity_usd",
            now,
            self.stale_after,
            expected_chain=expected_chain,
            expected_token_address=expected_token_address,
            expected_pair_address=expected_pair_address,
        )
        if not ok_l:
            return None, f"LIQUIDITY_{issue_l or 'UNKNOWN'}"
        try:
            liquidity = dec(snapshot.fields["liquidity_usd"].value)
        except Exception:
            return None, "LIQUIDITY_INVALID"
        if not liquidity.is_finite() or liquidity <= 0:
            return None, "LIQUIDITY_INVALID"
        return liquidity, None

    @staticmethod
    def _normalize_quote_timestamp(value: Any) -> tuple[datetime | None, str | None]:
        if value is None:
            return None, "QUOTE_TIMESTAMP_MISSING"
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str) and value.strip():
            text = value.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None, "QUOTE_TIMESTAMP_INVALID"
        else:
            return None, "QUOTE_TIMESTAMP_INVALID"
        try:
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None, "QUOTE_TIMESTAMP_INVALID"
            return parsed.astimezone(timezone.utc), None
        except (OverflowError, ValueError):
            return None, "QUOTE_TIMESTAMP_INVALID"

    def _validate_quote_timestamp(
        self, value: Any, now: datetime
    ) -> tuple[datetime | None, str | None]:
        observed_at, issue = self._normalize_quote_timestamp(value)
        if issue or observed_at is None:
            return observed_at, issue or "QUOTE_TIMESTAMP_INVALID"
        age_seconds = (ensure_utc(now) - observed_at).total_seconds()
        if age_seconds < 0:
            return observed_at, "QUOTE_TIMESTAMP_IN_FUTURE"
        if age_seconds > self.config.quote.max_quote_age_seconds:
            return observed_at, "QUOTE_STALE"
        return observed_at, None

    @staticmethod
    def _quote_fee_issue(value: Any) -> str | None:
        if value is None:
            return None
        if type(value) is not int or not 0 <= value <= MAX_QUOTE_FEE_BPS:
            return "QUOTE_INVALID_FEE_BPS"
        return None

    @staticmethod
    def _quote_fee_value(quote: Any, details: Any = None) -> Any:
        if isinstance(quote, dict):
            value = quote.get("fee_bps")
        else:
            value = getattr(quote, "fee_bps", None)
        if value is None and isinstance(details, dict):
            value = details.get("fee_bps")
        return value

    def _fee_assumption(
        self, quote_fee_bps: Any, *, quote_available: bool
    ) -> tuple[Decimal | None, str, str | None]:
        issue = self._quote_fee_issue(quote_fee_bps)
        if issue:
            return None, "INVALID_QUOTE_FEE", issue
        if quote_fee_bps is not None:
            return dec(quote_fee_bps), QUOTE_FEE_MODEL_SOURCE, None
        source = CONFIGURED_FEE_FALLBACK_SOURCE if quote_available else CONFIGURED_FEE_MODEL_SOURCE
        return dec(self.cfg.taker_fee_bps), source, None

    def _fetch_quote(
        self,
        *,
        input_mint: str,
        output_mint: str,
        amount_raw: int,
        now: datetime,
    ) -> QuoteFetchResult:
        if self.quote_source is None:
            provider = QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled"
            return QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="QUOTE_SOURCE_DISABLED",
                provider=provider,
                input_mint=input_mint,
                output_mint=output_mint,
                in_amount_raw=amount_raw,
                observed_at=None,
            )
        try:
            try:
                result = self.quote_source.get_quote(input_mint, output_mint, amount_raw, now)
            except TypeError:
                result = self.quote_source.get_quote(
                    input_mint=input_mint,
                    output_mint=output_mint,
                    amount_raw=amount_raw,
                    now=now,
                )
        except Exception as exc:
            return QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason=self._quote_error_text(f"QUOTE_SOURCE_ERROR:{type(exc).__name__}"),
                provider=QUOTE_PROVIDER_LABEL,
                input_mint=input_mint,
                output_mint=output_mint,
                in_amount_raw=amount_raw,
                observed_at=None,
            )
        if isinstance(result, dict):
            ok = result.get("ok") is True
            raw_reason = result.get("reason")
            result = QuoteFetchResult(
                ok=ok,
                status=str(result.get("status") or ("QUOTED" if ok else "QUOTE_ERROR")),
                reason=self._quote_error_text(raw_reason) if raw_reason else None,
                provider=self._safe_quote_label(result.get("provider") or QUOTE_PROVIDER_LABEL),
                input_mint=result.get("input_mint"),
                output_mint=result.get("output_mint"),
                in_amount_raw=result.get("in_amount_raw"),
                out_amount_raw=result.get("out_amount_raw"),
                fee_bps=result.get("fee_bps"),
                fee_mint=result.get("fee_mint"),
                platform_fee_amount_raw=result.get("platform_fee_amount_raw"),
                platform_fee_bps=result.get("platform_fee_bps"),
                platform_fee_mint=result.get("platform_fee_mint"),
                signature_fee_lamports=result.get("signature_fee_lamports"),
                signature_fee_payer=result.get("signature_fee_payer"),
                prioritization_fee_lamports=result.get("prioritization_fee_lamports"),
                prioritization_fee_payer=result.get("prioritization_fee_payer"),
                rent_fee_lamports=result.get("rent_fee_lamports"),
                rent_fee_payer=result.get("rent_fee_payer"),
                gasless=result.get("gasless"),
                price_impact_pct=result.get("price_impact_pct"),
                router=result.get("router"),
                quote_id=result.get("quote_id"),
                observed_at=result.get("observed_at"),
                raw_hash=result.get("raw_hash"),
            )
        if not isinstance(result, QuoteFetchResult):
            return QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="QUOTE_INVALID_SOURCE_RESULT",
                provider=QUOTE_PROVIDER_LABEL,
                input_mint=input_mint,
                output_mint=output_mint,
                in_amount_raw=amount_raw,
                observed_at=None,
            )
        observed_at, timestamp_issue = self._validate_quote_timestamp(result.observed_at, now)
        result_reason = self._quote_error_text(result.reason) if result.reason else None
        result_ok = result.ok is True
        if result_ok and self._quote_fee_issue(result.fee_bps):
            return replace(
                result,
                ok=False,
                status="QUOTE_ERROR",
                reason="QUOTE_INVALID_FEE_BPS",
                provider=self._safe_quote_label(result.provider),
                observed_at=observed_at,
            )
        if result_ok and timestamp_issue:
            return replace(
                result,
                ok=False,
                status="QUOTE_ERROR",
                reason=timestamp_issue,
                provider=self._safe_quote_label(result.provider),
                observed_at=observed_at,
            )
        return replace(
            result,
            ok=result_ok,
            reason=result_reason,
            provider=self._safe_quote_label(result.provider),
            observed_at=observed_at,
        )

    def fetch_exit_quote(
        self,
        *,
        now: datetime,
        snapshot: TokenSnapshot | None,
        position: dict[str, Any],
        chain: str | None = None,
        token_address: str | None = None,
        pair_address: str | None = None,
    ) -> dict[str, Any]:
        """Fetch the live sell-side quote for the open position size (no mid-price fallback)."""

        now = ensure_utc(now)
        chain = chain or str(position.get("chain") or "solana")
        token_address = token_address or str(position.get("token_address") or "")
        pair_address = pair_address or str(position.get("pair_address") or "")
        if snapshot is None:
            result = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="EXIT_QUOTE_CONTEXT_UNAVAILABLE",
                provider=QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled",
                observed_at=None,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": None,
                "observed_at": None,
                "quote": result,
                "details": result.serializable(),
            }
        if (
            snapshot.chain != chain
            or snapshot.token_address != token_address
            or snapshot.pair_address != pair_address
        ):
            result = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="EXIT_QUOTE_IDENTITY_MISMATCH",
                provider=QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled",
                observed_at=None,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_MISMATCH",
                "price": None,
                "liquidity": None,
                "observed_at": None,
                "quote": result,
                "details": result.serializable(),
            }
        liquidity, liquidity_issue = self._snapshot_liquidity(
            snapshot,
            now,
            expected_chain=chain,
            expected_token_address=token_address,
            expected_pair_address=pair_address,
        )
        if liquidity_issue or liquidity is None:
            result = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason=liquidity_issue or "LIQUIDITY_UNAVAILABLE",
                provider=QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled",
                observed_at=None,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": None,
                "observed_at": None,
                "quote": result,
                "details": result.serializable(),
            }
        decimals = self._resolve_token_decimals(
            snapshot,
            chain=chain,
            token_address=token_address,
            pair_address=pair_address,
        )
        if decimals is None:
            result = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="TOKEN_DECIMALS_UNKNOWN",
                provider=QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled",
                observed_at=None,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": liquidity,
                "observed_at": None,
                "quote": result,
                "details": result.serializable(),
            }
        position_qty = quantity(position.get("quantity") or 0)
        scale = Decimal(10) ** decimals
        amount_raw = int((position_qty * scale).to_integral_value(rounding=ROUND_DOWN))
        if amount_raw <= 0:
            result = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="QUOTE_AMOUNT_TOO_SMALL",
                provider=QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled",
                observed_at=None,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": liquidity,
                "observed_at": None,
                "quote": result,
                "details": result.serializable(),
            }
        quote_result = self._fetch_quote(
            input_mint=token_address,
            output_mint=USDC_MINT,
            amount_raw=amount_raw,
            now=now,
        )
        if not quote_result.ok or quote_result.out_amount_raw is None or quote_result.in_amount_raw is None:
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": liquidity,
                "observed_at": to_iso(quote_result.observed_at) if quote_result.observed_at else None,
                "quote": quote_result,
                "details": quote_result.serializable(),
            }
        if (
            quote_result.input_mint != token_address
            or quote_result.output_mint != USDC_MINT
            or quote_result.in_amount_raw != amount_raw
            or quote_result.out_amount_raw <= 0
        ):
            bad = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="QUOTE_INVALID_RESPONSE",
                provider=self._safe_quote_label(quote_result.provider),
                input_mint=token_address,
                output_mint=USDC_MINT,
                in_amount_raw=amount_raw,
                observed_at=quote_result.observed_at,
                raw_hash=quote_result.raw_hash,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": liquidity,
                "observed_at": to_iso(quote_result.observed_at) if quote_result.observed_at else None,
                "quote": bad,
                "details": bad.serializable(),
            }
        token_qty = Decimal(quote_result.in_amount_raw) / scale
        usd_out = money(Decimal(quote_result.out_amount_raw) / (Decimal(10) ** USDC_DECIMALS))
        if token_qty <= 0 or usd_out <= 0:
            bad = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="QUOTE_INVALID_OUTPUT",
                provider=self._safe_quote_label(quote_result.provider),
                input_mint=token_address,
                output_mint=USDC_MINT,
                in_amount_raw=amount_raw,
                out_amount_raw=quote_result.out_amount_raw,
                observed_at=quote_result.observed_at,
                raw_hash=quote_result.raw_hash,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": liquidity,
                "observed_at": to_iso(quote_result.observed_at) if quote_result.observed_at else None,
                "quote": bad,
                "details": bad.serializable(),
            }
        quote_price = price(usd_out / token_qty)
        if quote_price <= 0:
            bad = QuoteFetchResult(
                ok=False,
                status="QUOTE_ERROR",
                reason="QUOTE_INVALID_PRICE",
                provider=self._safe_quote_label(quote_result.provider),
                observed_at=quote_result.observed_at,
            )
            return {
                "ok": False,
                "issue": "EXIT_QUOTE_UNAVAILABLE",
                "price": None,
                "liquidity": liquidity,
                "observed_at": to_iso(quote_result.observed_at) if quote_result.observed_at else None,
                "quote": bad,
                "details": bad.serializable(),
            }
        assert quote_result.observed_at is not None
        return {
            "ok": True,
            "issue": None,
            "price": quote_price,
            "liquidity": liquidity,
            "observed_at": to_iso(quote_result.observed_at),
            "quote": quote_result,
            "details": quote_result.serializable(),
            "usd_out": usd_out,
            "token_qty": token_qty,
        }

    def fetch_risk_price_impact(
        self, *, snapshot: TokenSnapshot, now: datetime
    ) -> dict[str, Any]:
        """Fetch a signed read-only impact quote for the RiskEngine's $1k reference size.

        The quote is an observation, not a fill. Favorable negative impact remains in
        quote evidence, while the risk input is floored at zero because the risk gate
        measures adverse price impact only.
        """

        now = ensure_utc(now)
        amount_raw = int(RISK_IMPACT_NOTIONAL_USD * (Decimal(10) ** USDC_DECIMALS))

        def failed(reason: str, quote: QuoteFetchResult | None = None) -> dict[str, Any]:
            evidence: dict[str, Any] = {
                "status": quote.status if quote is not None else "UNAVAILABLE",
                "reason": reason,
                "risk_notional_usd": float(RISK_IMPACT_NOTIONAL_USD),
                "input_mint": USDC_MINT,
                "output_mint": snapshot.token_address,
                "amount_raw": amount_raw,
                "not_executed": True,
            }
            if quote is not None:
                evidence["quote"] = quote.serializable()
            return {
                "ok": False,
                "reason": reason,
                "quote": quote,
                "risk_notional_usd": RISK_IMPACT_NOTIONAL_USD,
                "amount_raw": amount_raw,
                "evidence": evidence,
            }

        if not self.require_live_quotes:
            return failed("RISK_IMPACT_LIVE_QUOTE_REQUIRED")
        if snapshot.chain != "solana":
            return failed("RISK_IMPACT_UNSUPPORTED_CHAIN")

        quote = self._fetch_quote(
            input_mint=USDC_MINT,
            output_mint=snapshot.token_address,
            amount_raw=amount_raw,
            now=now,
        )
        if not quote.ok:
            return failed(quote.reason or "RISK_IMPACT_QUOTE_UNAVAILABLE", quote)
        if (
            quote.input_mint != USDC_MINT
            or quote.output_mint != snapshot.token_address
            or quote.in_amount_raw != amount_raw
            or quote.out_amount_raw is None
            or quote.out_amount_raw <= 0
        ):
            return failed("RISK_IMPACT_QUOTE_INVALID_RESPONSE", quote)
        if quote.observed_at is None:
            return failed("RISK_IMPACT_QUOTE_TIMESTAMP_MISSING", quote)
        if quote.price_impact_pct is None or isinstance(quote.price_impact_pct, bool):
            return failed("RISK_IMPACT_VALUE_MISSING", quote)
        try:
            signed_impact = dec(quote.price_impact_pct)
        except Exception:
            return failed("RISK_IMPACT_VALUE_INVALID", quote)
        try:
            signed_impact_float = float(signed_impact)
        except (OverflowError, ValueError):
            return failed("RISK_IMPACT_VALUE_INVALID", quote)
        if (
            not signed_impact.is_finite()
            or not math.isfinite(signed_impact_float)
            or signed_impact < Decimal("-100")
        ):
            return failed("RISK_IMPACT_VALUE_INVALID", quote)

        risk_impact = max(Decimal("0"), signed_impact)
        evidence = {
            "status": "QUOTED",
            "risk_notional_usd": float(RISK_IMPACT_NOTIONAL_USD),
            "input_mint": USDC_MINT,
            "output_mint": snapshot.token_address,
            "amount_raw": amount_raw,
            "provider_price_impact_pct": signed_impact_float,
            "risk_price_impact_pct": float(risk_impact),
            "negative_impact_treatment": "FLOORED_TO_ZERO_FOR_ADVERSE_RISK",
            "not_executed": True,
            "quote": quote.serializable(),
        }
        return {
            "ok": True,
            "reason": None,
            "quote": quote,
            "risk_notional_usd": RISK_IMPACT_NOTIONAL_USD,
            "amount_raw": amount_raw,
            "provider_price_impact_pct": signed_impact,
            "risk_price_impact_pct": risk_impact,
            "evidence": evidence,
        }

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

        filled_orders = self.db.fetchall(
            "SELECT * FROM orders WHERE status IN ('FILLED', 'PARTIAL')"
        )
        for order in filled_orders:
            details = json_loads(order["details_json"], {})
            if not isinstance(details, dict) or details.get("fee_applied") is not True:
                continue
            try:
                fee_bps = dec(details.get("fee_bps"))
                fee_basis = dec(details.get("fee_basis_usd"))
                detail_fee = dec(details.get("fee_usd"))
                recorded_fee = dec(order["fee_usd"])
                fee_treatment = details.get("fee_treatment")
                fee_source = details.get("fee_model_source")
            except Exception:
                errors.append(f"ORDER_FEE_EVIDENCE_INVALID_{order['id']}")
                continue
            if (
                not fee_bps.is_finite()
                or fee_bps < 0
                or fee_bps > MAX_QUOTE_FEE_BPS
                or not fee_basis.is_finite()
                or fee_basis < 0
            ):
                errors.append(f"ORDER_FEE_EVIDENCE_INVALID_{order['id']}")
                continue
            order_basis = money(dec(order["filled_notional_usd"]))
            if abs(money(fee_basis) - order_basis) > TOLERANCE:
                errors.append(f"ORDER_FEE_BASIS_MISMATCH_{order['id']}")
            if fee_treatment == "EMBEDDED_IN_QUOTE_AMOUNT" and fee_source == QUOTE_FEE_MODEL_SOURCE:
                expected_fee = Decimal("0")
            elif fee_treatment == "CONFIGURED_FEE_FALLBACK_ADDITIONAL" and fee_source == CONFIGURED_FEE_FALLBACK_SOURCE:
                expected_fee = money(order_basis * fee_bps / Decimal("10000"))
            elif fee_treatment == "ADDITIONAL_DEMO_ESTIMATE" and fee_source == CONFIGURED_FEE_MODEL_SOURCE:
                expected_fee = money(order_basis * fee_bps / Decimal("10000"))
            else:
                errors.append(f"ORDER_FEE_EVIDENCE_INVALID_{order['id']}")
                continue
            if abs(expected_fee - recorded_fee) > TOLERANCE or abs(expected_fee - detail_fee) > TOLERANCE:
                errors.append(f"ORDER_FEE_MODEL_MISMATCH_{order['id']}")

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

    def _slippage_components(self, notional: Decimal, liquidity: Decimal) -> dict[str, Decimal]:
        base = dec(self.cfg.slippage_bps)
        latency = dec(self.cfg.latency_ms) / Decimal("1000") * LATENCY_ADVERSE_BPS_PER_SECOND
        liquidity_penalty = Decimal("0")
        if liquidity > 0:
            liquidity_penalty = notional / liquidity * Decimal("10000") * LIQUIDITY_PENALTY_FACTOR
        uncapped = base + latency + liquidity_penalty
        cap = dec(self.cfg.max_slippage_pct) * Decimal("100")
        return {
            "base_bps": base,
            "latency_bps": latency,
            "liquidity_penalty_bps": liquidity_penalty,
            "uncapped_total_bps": uncapped,
            "cap_bps": cap,
            "applied_bps": min(uncapped, cap),
        }

    def _slippage_model_evidence(
        self, notional: Decimal, liquidity: Decimal
    ) -> dict[str, Any]:
        components = self._slippage_components(notional, liquidity)
        return {
            "model": "CONFIGURED_DEMO_EXECUTION_BUFFER",
            "calibrated_against_fills": False,
            **{key: float(value) for key, value in components.items()},
            "note": (
                "Configured stress buffer only; it is not measured execution slippage and is "
                "not calibrated against real fills."
            ),
        }

    def _slippage_bps(self, notional: Decimal, liquidity: Decimal) -> Decimal:
        return self._slippage_components(notional, liquidity)["applied_bps"]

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
        *,
        fee_bps: Decimal | int | float | None = None,
        fee_model_source: str = CONFIGURED_FEE_MODEL_SOURCE,
        fee_included_in_quote: bool = False,
    ) -> dict[str, Any]:
        """Single deterministic exit-cost model shared by close_position and open-position marks."""

        exit_notional = quantity(position_qty * quote)
        max_exit_notional = money(liquidity * dec(self.cfg.max_position_pct_of_liquidity) / Decimal("100"))
        liquidity_blocked = exit_notional > max_exit_notional + TOLERANCE
        slippage_model = self._slippage_model_evidence(exit_notional, liquidity)
        slip_bps = dec(slippage_model["applied_bps"])
        effective = price(quote * (Decimal("1") - slip_bps / Decimal("10000")))
        gross = money(position_qty * effective)
        resolved_fee_bps = dec(self.cfg.taker_fee_bps if fee_bps is None else fee_bps)
        fee_rate = resolved_fee_bps / Decimal("10000")
        fee = Decimal("0") if fee_included_in_quote else money(gross * fee_rate)
        net = money(gross - fee)
        slippage_usd = money(position_qty * (quote - effective))
        return {
            "exit_notional_usd": exit_notional,
            "max_exit_notional_usd": max_exit_notional,
            "liquidity_blocked": liquidity_blocked,
            "slippage_bps": slip_bps,
            "slippage_model": slippage_model,
            "effective_price": effective,
            "gross_proceeds_usd": gross,
            "fee_bps": resolved_fee_bps,
            "fee_model_source": fee_model_source,
            "fee_treatment": (
                "EMBEDDED_IN_QUOTE_AMOUNT" if fee_included_in_quote
                else "CONFIGURED_FEE_FALLBACK_ADDITIONAL"
                if fee_model_source == CONFIGURED_FEE_FALLBACK_SOURCE
                else "ADDITIONAL_DEMO_ESTIMATE"
            ),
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
        signal_key: str | None = None,
        fill_result: str | None = None,
        quote_source: str | None = None,
        quote_status: str | None = None,
        execution_label: str = SIMULATION_LABEL,
    ) -> int:
        if signal_key:
            existing = self._existing_order_for_signal(signal_key)
            if existing is not None:
                return int(existing["id"])
        resolved_fill_result = fill_result or (
            "FILLED" if status in {"FILLED", "PARTIAL"}
            else "UNFILLED" if status == "BLOCKED"
            else "REJECTED"
        )
        payload_details = dict(details or {})
        payload_details.setdefault("simulated", True)
        payload_details.setdefault("execution_label", execution_label)
        payload_details.setdefault("fill_label", FILL_SIMULATION_LABEL)
        payload_details.setdefault("pnl_label", PNL_SIMULATION_LABEL)
        payload_details.setdefault("fill_result", resolved_fill_result)
        try:
            with self.db.transaction(immediate=True) as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO orders(
                        trade_id, created_at, chain, token_address, pair_address, symbol, side, status, reason,
                        requested_notional_usd, requested_quantity, quote_price_usd, effective_price_usd,
                        filled_quantity, filled_notional_usd, fee_usd, slippage_usd, fill_ratio, latency_ms,
                        is_synthetic, snapshot_id, quote_observed_at, details_json,
                        signal_key, execution_label, fill_result, quote_source, quote_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_id, to_iso(now), chain, token_address, pair_address, symbol, side, status, reason,
                        fnum(requested_notional), fnum(requested_quantity), fnum(quote_price), fnum(effective_price),
                        fnum(filled_quantity) or 0.0, fnum(filled_notional) or 0.0, fnum(fee) or 0.0,
                        fnum(slippage) or 0.0, fnum(fill_ratio) or 0.0, int(self.cfg.latency_ms),
                        1 if is_synthetic else 0, snapshot_id, quote_observed_at,
                        json_dumps(payload_details),
                        signal_key, execution_label, resolved_fill_result, quote_source, quote_status,
                    ),
                )
                return int(cursor.lastrowid)
        except sqlite3.IntegrityError:
            existing = self._existing_order_for_signal(signal_key)
            if existing is not None:
                return int(existing["id"])
            raise

    @staticmethod
    def _reject(
        order_id: int | None,
        reason: str,
        detail: str = "",
        trade_id: int | None = None,
        *,
        status: str = "REJECTED",
    ) -> ExecutionResult:
        return ExecutionResult(
            ok=False, status=status, reason=reason, order_id=order_id, trade_id=trade_id, detail=detail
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
        signal_reasons: list[str] | None = None,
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
        signal_key = self._buy_signal_key(
            snapshot=snapshot,
            snapshot_id=snapshot_id,
            assessment_id=assessment_id,
            reason=reason,
            requested=requested_notional_usd,
        )
        existing_order = self._existing_order_for_signal(signal_key)
        if existing_order is not None:
            return self._result_from_existing_order(existing_order)
        details: dict[str, Any] = {
            "assumptions": (
                "live-paper simulated fill: quote-derived price and total feeBps estimate when available, "
                "configured demo fee fallback, and configured slippage; not an executed trade or guaranteed fill"
                if self.require_live_quotes
                else "deterministic paper fill: snapshot price + configured fee, slippage, latency model, partial-fill rule"
            ),
            "fee_bps": self.cfg.taker_fee_bps,
            "configured_fee_bps": self.cfg.taker_fee_bps,
            "fee_model_source": (
                CONFIGURED_FEE_FALLBACK_SOURCE if self.require_live_quotes else CONFIGURED_FEE_MODEL_SOURCE
            ),
            "fee_applied": False,
            "fee_model_note": FEE_MODEL_NOTE,
            "base_slippage_bps": self.cfg.slippage_bps,
            "latency_ms": self.cfg.latency_ms,
            "latency_adverse_bps_per_second": float(LATENCY_ADVERSE_BPS_PER_SECOND),
            "liquidity_penalty_factor": float(LIQUIDITY_PENALTY_FACTOR),
            "assessment_id": assessment_id,
            "signal_key": signal_key,
            "signal": {
                "side": "BUY",
                "reason": reason,
                "reasons": self._signal_reasons(reason, signal_reasons),
                "snapshot_id": snapshot_id,
                "assessment_id": assessment_id,
                "chain": chain,
                "token_address": token,
                "pair_address": pair,
                "observed_at": to_iso(snapshot.observed_at),
                "fetched_at": to_iso(snapshot.fetched_at),
            },
            "source_timestamps": {
                "snapshot_observed_at": to_iso(snapshot.observed_at),
                "snapshot_fetched_at": to_iso(snapshot.fetched_at),
                "quote_observed_at": quote_observed,
            },
            # Legacy field names kept for the existing UI: net-of-estimated-exit-costs.
            "simulation_label": SIMULATION_LABEL,
            "simulated": True,
            "execution_label": SIMULATION_LABEL,
            "fill_label": FILL_SIMULATION_LABEL,
            "pnl_label": PNL_SIMULATION_LABEL,
            "fill_result": "UNFILLED",
            "quote_status": "UNKNOWN" if self.require_live_quotes else "SNAPSHOT_PRICE_USED",
            "quote_source": None,
        }

        def reject(
            reason_code: str,
            extra: dict[str, Any] | None = None,
            *,
            status: str = "REJECTED",
            fill_result: str | None = None,
            quote_source: str | None = None,
            quote_status: str | None = None,
        ) -> ExecutionResult:
            data = dict(details)
            if extra:
                data.update(extra)
            resolved_fill = fill_result or ("UNFILLED" if status == "BLOCKED" else "REJECTED")
            data["fill_result"] = resolved_fill
            data["execution_label"] = SIMULATION_LABEL
            data["fill_label"] = FILL_SIMULATION_LABEL
            data["pnl_label"] = PNL_SIMULATION_LABEL
            data["simulated"] = True
            if quote_source is not None:
                data["quote_source"] = quote_source
            if quote_status is not None:
                data["quote_status"] = quote_status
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
                side="BUY", status=status, reason=reason_code,
                requested_notional=requested_display, quote_price=None,
                is_synthetic=synthetic, snapshot_id=snapshot_id, quote_observed_at=quote_observed,
                details=data, signal_key=signal_key, fill_result=resolved_fill,
                quote_source=data.get("quote_source"), quote_status=data.get("quote_status"),
            )
            return self._reject(
                order_id, reason_code, extra.get("detail", "") if extra else "", status=status
            )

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

        if self.require_live_quotes:
            liquidity, quote_issue = self._snapshot_liquidity(
                snapshot, now,
                expected_chain=expected_chain,
                expected_token_address=expected_token_address,
                expected_pair_address=expected_pair_address,
            )
            quote: Decimal | None = None
        else:
            quote, liquidity, quote_issue = self._entry_quote(
                snapshot, now,
                expected_chain=expected_chain,
                expected_token_address=expected_token_address,
                expected_pair_address=expected_pair_address,
            )
        if quote_issue or liquidity is None:
            if self.require_live_quotes:
                provider_label = QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled"
                details["quote"] = {
                    "provider": provider_label,
                    "status": "UNKNOWN",
                    "reason": quote_issue,
                    "observed_at": None,
                    "note": "No trustworthy quote; paper order left unfilled.",
                }
                details["quote_status"] = "UNKNOWN"
                details["quote_source"] = provider_label
                return reject(
                    "ENTRY_QUOTE_UNAVAILABLE",
                    {"detail": quote_issue},
                    status="BLOCKED",
                    fill_result="UNFILLED",
                    quote_source=provider_label,
                    quote_status="UNKNOWN",
                )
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

        assert liquidity is not None
        if quote is not None:
            details["quote_price_usd"] = float(quote)
        details["liquidity_usd"] = float(liquidity)
        details["quote"] = details.get("quote") or {
            "provider": "snapshot_price",
            "status": "SNAPSHOT_PRICE_USED",
            "price_usd": float(quote) if quote is not None else None,
            "observed_at": quote_observed,
            "note": "Snapshot price model (not a live size quote); paper fills remain simulated.",
        }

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

        quote_source_label = "snapshot_price"
        quote_status_label = "SNAPSHOT_PRICE_USED"
        applied_fee_bps, fee_model_source, fee_issue = self._fee_assumption(
            None, quote_available=self.require_live_quotes
        )
        if self.require_live_quotes:
            provider_label = QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled"
            if quote is None:
                decimals = self._resolve_token_decimals(
                    snapshot, chain=chain, token_address=token, pair_address=pair
                )
                if decimals is None:
                    details["quote"] = {
                        "provider": provider_label,
                        "status": "UNKNOWN",
                        "reason": "TOKEN_DECIMALS_UNKNOWN",
                        "observed_at": None,
                        "note": "No trustworthy size quote; token decimals are unknown.",
                    }
                    details["quote_status"] = "UNKNOWN"
                    details["quote_source"] = provider_label
                    return reject(
                        "ENTRY_QUOTE_UNAVAILABLE",
                        {"detail": "TOKEN_DECIMALS_UNKNOWN"},
                        status="BLOCKED",
                        fill_result="UNFILLED",
                        quote_source=provider_label,
                        quote_status="UNKNOWN",
                    )
                raw_amount = int(
                    (filled_notional * (Decimal(10) ** USDC_DECIMALS)).to_integral_value(
                        rounding=ROUND_HALF_UP
                    )
                )
                quote_result = self._fetch_quote(
                    input_mint=USDC_MINT,
                    output_mint=token,
                    amount_raw=raw_amount,
                    now=now,
                )
                quote_source_label = self._safe_quote_label(quote_result.provider)
                details["quote_source"] = quote_source_label
                if (
                    not quote_result.ok
                    or quote_result.out_amount_raw is None
                    or quote_result.in_amount_raw is None
                ):
                    details["quote"] = quote_result.serializable()
                    details["quote_status"] = "UNKNOWN"
                    details["quote_error"] = quote_result.reason
                    return reject(
                        "ENTRY_QUOTE_UNAVAILABLE",
                        {
                            "detail": quote_result.reason or "QUOTE_UNAVAILABLE",
                            "quote_status": "UNKNOWN",
                            "quote_source": quote_source_label,
                        },
                        status="BLOCKED",
                        fill_result="UNFILLED",
                        quote_source=quote_source_label,
                        quote_status="UNKNOWN",
                    )
                if (
                    quote_result.input_mint != USDC_MINT
                    or quote_result.output_mint != token
                    or quote_result.in_amount_raw != raw_amount
                    or quote_result.out_amount_raw <= 0
                ):
                    details["quote"] = quote_result.serializable()
                    details["quote_status"] = "UNKNOWN"
                    details["quote_error"] = "QUOTE_INVALID_RESPONSE"
                    return reject(
                        "ENTRY_QUOTE_UNAVAILABLE",
                        {
                            "detail": "QUOTE_INVALID_RESPONSE",
                            "quote_status": "UNKNOWN",
                            "quote_source": quote_source_label,
                        },
                        status="BLOCKED",
                        fill_result="UNFILLED",
                        quote_source=quote_source_label,
                        quote_status="UNKNOWN",
                    )
                applied_fee_bps, fee_model_source, fee_issue = self._fee_assumption(
                    quote_result.fee_bps, quote_available=True
                )
                if fee_issue or applied_fee_bps is None:
                    details["quote"] = quote_result.serializable()
                    details["quote_status"] = "UNKNOWN"
                    details["quote_error"] = fee_issue or "QUOTE_INVALID_FEE_BPS"
                    return reject(
                        "ENTRY_QUOTE_UNAVAILABLE",
                        {"detail": fee_issue or "QUOTE_INVALID_FEE_BPS"},
                        status="BLOCKED",
                        fill_result="UNFILLED",
                        quote_source=quote_source_label,
                        quote_status="UNKNOWN",
                    )
                quote_usd = money(
                    Decimal(quote_result.in_amount_raw) / (Decimal(10) ** USDC_DECIMALS)
                )
                token_qty = Decimal(quote_result.out_amount_raw) / (Decimal(10) ** decimals)
                if quote_usd <= 0 or token_qty <= 0:
                    details["quote"] = quote_result.serializable()
                    details["quote_status"] = "UNKNOWN"
                    details["quote_error"] = "QUOTE_INVALID_OUTPUT"
                    return reject(
                        "ENTRY_QUOTE_UNAVAILABLE",
                        {
                            "detail": "QUOTE_INVALID_OUTPUT",
                            "quote_status": "UNKNOWN",
                            "quote_source": quote_source_label,
                        },
                        status="BLOCKED",
                        fill_result="UNFILLED",
                        quote_source=quote_source_label,
                        quote_status="UNKNOWN",
                    )
                quoted_price = price(quote_usd / token_qty)
                if quoted_price <= 0:
                    details["quote"] = quote_result.serializable()
                    details["quote_status"] = "UNKNOWN"
                    details["quote_error"] = "QUOTE_INVALID_PRICE"
                    return reject(
                        "ENTRY_QUOTE_UNAVAILABLE",
                        {
                            "detail": "QUOTE_INVALID_PRICE",
                            "quote_status": "UNKNOWN",
                            "quote_source": quote_source_label,
                        },
                        status="BLOCKED",
                        fill_result="UNFILLED",
                        quote_source=quote_source_label,
                        quote_status="UNKNOWN",
                    )
                if quote_usd > cash + TOLERANCE:
                    return reject(
                        "INSUFFICIENT_PAPER_CASH",
                        {"required_usd": float(quote_usd), "available_cash_usd": float(cash)},
                    )
                quote = quoted_price
                filled_notional = quote_usd
                fill_ratio = (
                    min(Decimal("1"), filled_notional / requested)
                    if requested > 0 else Decimal("0")
                )
                quote_observed = to_iso(quote_result.observed_at)
                quote_metadata = quote_result.serializable()
                quote_metadata.update(
                    {
                        "implied_price_usd": float(quote),
                        "quote_usd_in": float(quote_usd),
                        "quote_token_qty": str(token_qty),
                        "not_executed": True,
                    }
                )
                details["quote"] = quote_metadata
                details["quote_status"] = "QUOTED"
                details["quote_source"] = quote_source_label
                details["quote_price_usd"] = float(quote)
                details["quote_price_impact_pct"] = quote_result.price_impact_pct
                details["quote_fee_bps"] = quote_result.fee_bps
                details["source_timestamps"]["quote_observed_at"] = quote_observed
                quote_status_label = "QUOTED"
        assert quote is not None and quote > 0

        assert applied_fee_bps is not None
        fee_included_in_quote = fee_model_source == QUOTE_FEE_MODEL_SOURCE
        fee = (
            Decimal("0")
            if fee_included_in_quote
            else money(filled_notional * applied_fee_bps / Decimal("10000"))
        )
        total_debit = money(filled_notional + fee)
        if total_debit > cash + TOLERANCE:
            return reject("INSUFFICIENT_PAPER_CASH", {"required_usd": float(total_debit), "available_cash_usd": float(cash)})

        slippage_model = self._slippage_model_evidence(filled_notional, liquidity)
        slip_bps = dec(slippage_model["applied_bps"])
        effective = price(quote * (Decimal("1") + slip_bps / Decimal("10000")))
        filled_quantity = quantity(filled_notional / effective)
        if filled_quantity <= 0:
            return reject("FILL_TOO_SMALL")
        slippage_usd = money(filled_quantity * (effective - quote))
        total_costs = money(fee + slippage_usd)
        stop_price = price(effective * (Decimal("1") - dec(self.cfg.stop_loss_pct) / Decimal("100")))
        take_profit_price = price(effective * (Decimal("1") + dec(self.cfg.take_profit_pct) / Decimal("100")))
        order_status = "FILLED" if fill_ratio >= Decimal("0.999999") else "PARTIAL"
        details.update(
            {
                "fill_ratio": float(fill_ratio),
                "slippage_bps": float(slip_bps),
                "slippage_model": slippage_model,
                "cost_scope": dict(PAPER_COST_SCOPE),
                "filled_notional_usd": float(filled_notional),
                "fee_bps": float(applied_fee_bps),
                "configured_fee_bps": self.cfg.taker_fee_bps,
                "fee_model_source": fee_model_source,
                "fee_treatment": (
                    "EMBEDDED_IN_QUOTE_AMOUNT" if fee_included_in_quote
                    else "CONFIGURED_FEE_FALLBACK_ADDITIONAL"
                    if fee_model_source == CONFIGURED_FEE_FALLBACK_SOURCE
                    else "ADDITIONAL_DEMO_ESTIMATE"
                ),
                "fee_basis_usd": float(filled_notional),
                "fee_applied": True,
                "fee_model_note": FEE_MODEL_NOTE,
                "fee_usd": float(fee),
                "slippage_usd": float(slippage_usd),
                "effective_price_usd": float(effective),
                "stop_loss_price_usd": float(stop_price),
                "take_profit_price_usd": float(take_profit_price),
                "remaining_unfilled_cancelled_usd": float(
                    max(Decimal("0"), requested - filled_notional)
                ),
                "fill_result": "FILLED" if order_status == "FILLED" else "PARTIAL",
                "quote_source": quote_source_label,
                "quote_status": quote_status_label,
                "execution_label": SIMULATION_LABEL,
                "fill_label": FILL_SIMULATION_LABEL,
                "pnl_label": PNL_SIMULATION_LABEL,
                "simulated": True,
            }
        )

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
                        pnl_before_costs_usd, entry_reason, entry_assessment_id, synthetic,
                        execution_label
                    ) VALUES ('FORWARD_PAPER', ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
                    """,
                    (
                        chain, token, pair, symbol, to_iso(now), float(filled_quantity),
                        float(price(quote)), float(effective), float(filled_notional), float(fee),
                        float(slippage_usd), float(total_costs), reason, assessment_id,
                        1 if synthetic else 0, SIMULATION_LABEL,
                    ),
                )
                trade_id = int(trade_cursor.lastrowid)
                order_cursor = conn.execute(
                    """
                    INSERT INTO orders(
                        trade_id, created_at, chain, token_address, pair_address, symbol, side, status, reason,
                        requested_notional_usd, quote_price_usd, effective_price_usd, filled_quantity,
                        filled_notional_usd, fee_usd, slippage_usd, fill_ratio, latency_ms, is_synthetic,
                        snapshot_id, quote_observed_at, details_json,
                        signal_key, execution_label, fill_result, quote_source, quote_status
                    ) VALUES (?, ?, ?, ?, ?, ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_id, to_iso(now), chain, token, pair, symbol, order_status, reason,
                        float(requested), float(price(quote)), float(effective), float(filled_quantity),
                        float(filled_notional), float(fee), float(slippage_usd), float(fill_ratio),
                        int(self.cfg.latency_ms), 1 if synthetic else 0, snapshot_id, quote_observed,
                        json_dumps(details),
                        signal_key, SIMULATION_LABEL,
                        "FILLED" if order_status == "FILLED" else "PARTIAL",
                        quote_source_label, quote_status_label,
                    ),
                )
                order_id = int(order_cursor.lastrowid)
                conn.execute(
                    """
                    INSERT INTO positions(
                        trade_id, chain, token_address, pair_address, symbol, quantity, cost_basis_usd,
                        entry_quote_price_usd, entry_fill_price_usd, opened_at, stop_loss_price_usd,
                        take_profit_price_usd, status, synthetic, entry_snapshot_id, entry_assessment_id,
                        execution_label
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?)
                    """,
                    (
                        trade_id, chain, token, pair, symbol, float(filled_quantity), float(total_debit),
                        float(price(quote)), float(effective), to_iso(now), float(stop_price),
                        float(take_profit_price), 1 if synthetic else 0, snapshot_id, assessment_id,
                        SIMULATION_LABEL,
                    ),
                )
                after_notional = money(live_cash - filled_notional)
                conn.execute(
                    """
                    INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                       balance_after_usd, memo, synthetic, execution_label)
                    VALUES (?, 'BUY_NOTIONAL', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        to_iso(now), order_id, trade_id, float(-filled_notional), float(after_notional),
                        f"Paper buy {symbol}: filled notional", 1 if synthetic else 0, SIMULATION_LABEL,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                       balance_after_usd, memo, synthetic, execution_label)
                    VALUES (?, 'BUY_FEE', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        to_iso(now), order_id, trade_id, float(-fee), float(final_cash),
                        f"Paper buy {symbol}: simulated fee", 1 if synthetic else 0, SIMULATION_LABEL,
                    ),
                )
                conn.execute(
                    "UPDATE portfolios SET cash_balance_usd = ?, updated_at = ? WHERE id = 1",
                    (float(final_cash), to_iso(now)),
                )
        except sqlite3.IntegrityError:
            existing_order = self._existing_order_for_signal(signal_key)
            if existing_order is not None:
                return self._result_from_existing_order(existing_order)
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
        signal_key: str | None = None,
        quote_source: str | None = None,
        quote_status: str = "UNKNOWN",
        quote_details: dict[str, Any] | None = None,
    ) -> ExecutionResult:
        data = {
            "assumptions": "exit blocked; position remains open and is not silently marked as sold",
            "blocked_reason": reason,
            "simulated": True,
            "execution_label": SIMULATION_LABEL,
            "fill_label": FILL_SIMULATION_LABEL,
            "pnl_label": PNL_SIMULATION_LABEL,
            "fill_result": "UNFILLED",
            "quote_status": quote_status,
            "quote_source": quote_source,
            "signal_key": signal_key,
        }
        if quote_details is not None:
            data["quote"] = quote_details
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
            signal_key=signal_key,
            fill_result="UNFILLED",
            quote_source=quote_source,
            quote_status=quote_status,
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
        signal_reasons: list[str] | None = None,
        exit_quote: dict[str, Any] | None = None,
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
        exit_reasons = self._signal_reasons(exit_reason, signal_reasons)
        signal_key = self._sell_signal_key(
            trade_id=trade_id,
            snapshot=snapshot,
            snapshot_id=snapshot_id,
            assessment_id=assessment_id,
            exit_reason=exit_reason,
            quantity_value=position_qty,
            position=position,
        )
        existing_order = self._existing_order_for_signal(signal_key)
        if existing_order is not None:
            return self._result_from_existing_order(existing_order)
        snapshot_quote_observed = (
            to_iso(snapshot.fields["price_usd"].observed_at)
            if snapshot and "price_usd" in snapshot.fields
            else (to_iso(snapshot.observed_at) if snapshot else None)
        )
        signal_info = {
            "side": "SELL",
            "exit_reason": exit_reason,
            "reasons": exit_reasons,
            "trade_id": trade_id,
            "snapshot_id": snapshot_id,
            "assessment_id": assessment_id,
            "chain": position["chain"],
            "token_address": position["token_address"],
            "pair_address": position["pair_address"],
            "observed_at": to_iso(snapshot.observed_at) if snapshot else None,
            "fetched_at": to_iso(snapshot.fetched_at) if snapshot else None,
        }

        def blocked(
            reason_code: str,
            quote_value: Decimal | None = None,
            extra: dict[str, Any] | None = None,
            *,
            quote_source: str | None = None,
            quote_status: str = "UNKNOWN",
            quote_details: dict[str, Any] | None = None,
        ) -> ExecutionResult:
            data = {
                "exit_reason": exit_reason,
                "signal": signal_info,
                "signal_key": signal_key,
                "source_timestamps": {
                    "snapshot_observed_at": to_iso(snapshot.observed_at) if snapshot else None,
                    "snapshot_fetched_at": to_iso(snapshot.fetched_at) if snapshot else None,
                    "quote_observed_at": snapshot_quote_observed,
                },
            }
            data.update(extra or {})
            return self._blocked_sell(
                now=now, position=position, reason=reason_code, quote=quote_value,
                snapshot_id=snapshot_id, quote_observed_at=snapshot_quote_observed,
                details=data, signal_key=signal_key, quote_source=quote_source,
                quote_status=quote_status, quote_details=quote_details,
            )

        if snapshot is None:
            return blocked("EXIT_QUOTE_UNAVAILABLE", extra={"detail": "No observation for open position"})

        quote_source_label = "snapshot_price"
        quote_status_label = "SNAPSHOT_PRICE_USED"
        quote_details: dict[str, Any] = {}
        applied_fee_bps, fee_model_source, fee_issue = self._fee_assumption(
            None, quote_available=self.require_live_quotes
        )
        if self.require_live_quotes:
            context = exit_quote if exit_quote is not None else self.fetch_exit_quote(
                now=now, snapshot=snapshot, position=position
            )
            context_quote = context.get("quote")
            quote_source_label = self._safe_quote_label(
                getattr(context_quote, "provider", None)
                or (context.get("details") or {}).get("provider")
                or (QUOTE_PROVIDER_LABEL if self.config.quote.enabled else "quote_disabled")
            )
            quote_details = context.get("details") if isinstance(context.get("details"), dict) else {}
            if not context.get("ok"):
                issue = str(context.get("issue") or "EXIT_QUOTE_UNAVAILABLE")
                reason = "EXIT_QUOTE_MISMATCH" if issue.endswith("_MISMATCH") else "EXIT_QUOTE_UNAVAILABLE"
                return blocked(
                    reason,
                    None,
                    {"detail": quote_details.get("reason") or issue},
                    quote_source=quote_source_label,
                    quote_status="UNKNOWN",
                    quote_details=quote_details,
                )
            quote = context.get("price")
            liquidity = context.get("liquidity")
            if quote is None or liquidity is None:
                return blocked(
                    "EXIT_QUOTE_UNAVAILABLE",
                    None,
                    {"detail": "QUOTE_CONTEXT_INVALID"},
                    quote_source=quote_source_label,
                    quote_status="UNKNOWN",
                    quote_details=quote_details,
                )
            quote_observed_at, quote_time_issue = self._validate_quote_timestamp(
                context.get("observed_at"), now
            )
            if quote_time_issue or quote_observed_at is None:
                return blocked(
                    "EXIT_QUOTE_UNAVAILABLE",
                    None,
                    {"detail": quote_time_issue or "QUOTE_TIMESTAMP_INVALID"},
                    quote_source=quote_source_label,
                    quote_status="UNKNOWN",
                    quote_details=quote_details,
                )
            quote_observed = to_iso(quote_observed_at)
            quote_status_label = "QUOTED"
            quote_fee_bps = self._quote_fee_value(context_quote, quote_details)
            applied_fee_bps, fee_model_source, fee_issue = self._fee_assumption(
                quote_fee_bps, quote_available=True
            )
            if fee_issue or applied_fee_bps is None:
                return blocked(
                    "EXIT_QUOTE_UNAVAILABLE",
                    quote,
                    {"detail": fee_issue or "QUOTE_INVALID_FEE_BPS"},
                    quote_source=quote_source_label,
                    quote_status="UNKNOWN",
                    quote_details=quote_details,
                )
        else:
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
            quote_details = {
                "provider": "snapshot_price",
                "status": "SNAPSHOT_PRICE_USED",
                "price_usd": float(quote),
                "observed_at": quote_observed,
                "note": "Snapshot price model (not a live size quote); paper fills remain simulated.",
            }
        assert quote is not None and liquidity is not None
        if not quote_details:
            quote_details = {
                "provider": quote_source_label,
                "status": quote_status_label,
                "price_usd": float(quote),
                "observed_at": quote_observed,
                "note": "Not an executed trade and not a guaranteed fill.",
            }

        failure_key = f"SELL:{position['chain']}:{position['token_address']}:{position_qty}:{quote_observed}:{exit_reason}"
        if self._simulated_failure(self.cfg.sell_failure_probability, failure_key):
            return blocked(
                "SIMULATED_SELL_FAILURE",
                quote,
                quote_source=quote_source_label,
                quote_status=quote_status_label,
                quote_details=quote_details,
            )

        assert applied_fee_bps is not None
        estimate = self._exit_estimate(
            quote,
            liquidity,
            position_qty,
            fee_bps=applied_fee_bps,
            fee_model_source=fee_model_source,
            fee_included_in_quote=fee_model_source == QUOTE_FEE_MODEL_SOURCE,
        )
        if estimate["liquidity_blocked"]:
            return blocked(
                "EXIT_EXCEEDS_LIQUIDITY_LIMIT",
                quote,
                {
                    "exit_notional_usd": float(estimate["exit_notional_usd"]),
                    "max_exit_usd": float(estimate["max_exit_notional_usd"]),
                    "liquidity_usd": float(liquidity),
                },
                quote_source=quote_source_label,
                quote_status=quote_status_label,
                quote_details=quote_details,
            )

        slip_bps = estimate["slippage_bps"]
        effective = estimate["effective_price"]
        if effective <= 0:
            return blocked(
                "EXIT_PRICE_INVALID",
                quote,
                quote_source=quote_source_label,
                quote_status=quote_status_label,
                quote_details=quote_details,
            )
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
            "signal": signal_info,
            "signal_key": signal_key,
            "quote": quote_details,
            "quote_source": quote_source_label,
            "quote_status": quote_status_label,
            "quote_price_usd": float(quote),
            "effective_price_usd": float(effective),
            "slippage_bps": float(slip_bps),
            "slippage_model": estimate["slippage_model"],
            "cost_scope": dict(PAPER_COST_SCOPE),
            "fee_bps": float(estimate["fee_bps"]),
            "configured_fee_bps": self.cfg.taker_fee_bps,
            "fee_model_source": estimate["fee_model_source"],
            "fee_treatment": estimate["fee_treatment"],
            "fee_basis_usd": float(gross),
            "fee_applied": True,
            "fee_model_note": FEE_MODEL_NOTE,
            "base_slippage_bps": self.cfg.slippage_bps,
            "fee_usd": float(fee),
            "slippage_usd": float(slippage_usd),
            "gross_proceeds_usd": float(gross),
            "net_proceeds_usd": float(net),
            "pnl_before_costs_usd": float(raw_pnl),
            "realized_pnl_usd": float(realized),
            "total_costs_usd": float(total_costs),
            "assessment_id": assessment_id,
            "source_timestamps": {
                "snapshot_observed_at": to_iso(snapshot.observed_at),
                "snapshot_fetched_at": to_iso(snapshot.fetched_at),
                "quote_observed_at": quote_observed,
            },
            "simulated": True,
            "execution_label": SIMULATION_LABEL,
            "fill_label": FILL_SIMULATION_LABEL,
            "pnl_label": PNL_SIMULATION_LABEL,
            "fill_result": "FILLED",
            "assumptions": (
                "exit at read-only quote-derived price; quote total feeBps estimate when available, "
                "configured demo fee fallback, and configured slippage; simulation only, not an executed fill"
                if self.require_live_quotes
                else "exit at current quote minus deterministic slippage/fee; gap and thin-pool risk can make real fills worse"
            ),
        }

        try:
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
                        snapshot_id, quote_observed_at, details_json,
                        signal_key, execution_label, fill_result, quote_source, quote_status
                    ) VALUES (?, ?, ?, ?, ?, ?, 'SELL', 'FILLED', ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_id, to_iso(now), position["chain"], position["token_address"], position["pair_address"],
                        position["symbol"], exit_reason, float(position_qty), float(price(quote)), float(effective),
                        float(position_qty), float(gross), float(fee), float(slippage_usd), int(self.cfg.latency_ms),
                        1 if synthetic else 0, snapshot_id, quote_observed, json_dumps(details),
                        signal_key, SIMULATION_LABEL, "FILLED", quote_source_label, quote_status_label,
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
                                       balance_after_usd, memo, synthetic, execution_label)
                    VALUES (?, 'SELL_PROCEEDS', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        to_iso(now), order_id, trade_id, float(gross), float(cash_after_gross),
                        f"Paper sell {position['symbol']}: gross simulated proceeds",
                        1 if synthetic else 0, SIMULATION_LABEL,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO ledger(created_at, entry_type, order_id, trade_id, cash_delta_usd,
                                       balance_after_usd, memo, synthetic, execution_label)
                    VALUES (?, 'SELL_FEE', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        to_iso(now), order_id, trade_id, float(-fee), float(cash_final),
                        f"Paper sell {position['symbol']}: simulated fee",
                        1 if synthetic else 0, SIMULATION_LABEL,
                    ),
                )
                conn.execute(
                    """
                    UPDATE portfolios SET cash_balance_usd = ?, realized_pnl_usd = ?, updated_at = ?
                    WHERE id = 1
                    """,
                    (float(cash_final), float(realized_final), to_iso(now)),
                )
        except sqlite3.IntegrityError:
            existing_order = self._existing_order_for_signal(signal_key)
            if existing_order is not None:
                return self._result_from_existing_order(existing_order)
            raise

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
        exit_quote: dict[str, Any] | None = None,
    ) -> ExecutionResult | None:
        opened = self.get_open_position()
        if not opened:
            return None
        position = opened["position"]
        decision_reasons = list(decision.reasons) if decision is not None else None
        if snapshot is None or (
            snapshot.chain != position["chain"]
            or snapshot.token_address != position["token_address"]
            or snapshot.pair_address != position["pair_address"]
        ):
            return self.close_position(
                now=now, exit_reason="QUOTE_UNAVAILABLE", snapshot=None,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
                signal_reasons=decision_reasons,
                exit_quote=exit_quote,
            )

        precomputed: dict[str, Any] | None = None
        if self.require_live_quotes:
            precomputed = exit_quote if exit_quote is not None else self.fetch_exit_quote(
                now=now, snapshot=snapshot, position=position
            )
            if not precomputed.get("ok"):
                return self.close_position(
                    now=now, exit_reason="QUOTE_UNAVAILABLE", snapshot=snapshot,
                    assessment_id=assessment_id, snapshot_id=snapshot_id,
                    signal_reasons=decision_reasons,
                    exit_quote=precomputed,
                )
            quote = precomputed.get("price")
            if quote is None:
                return self.close_position(
                    now=now, exit_reason="QUOTE_UNAVAILABLE", snapshot=snapshot,
                    assessment_id=assessment_id, snapshot_id=snapshot_id,
                    signal_reasons=decision_reasons,
                    exit_quote=precomputed,
                )
        else:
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
                    signal_reasons=decision_reasons,
                )

        if quote <= dec(position["stop_loss_price_usd"]):
            return self.close_position(
                now=now, exit_reason="STOP_LOSS", snapshot=snapshot,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
                signal_reasons=decision_reasons, exit_quote=precomputed,
            )
        if decision is None or decision.label != "PAPER_BUY_CANDIDATE":
            return self.close_position(
                now=now, exit_reason="RISK_DETERIORATION", snapshot=snapshot,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
                signal_reasons=decision_reasons, exit_quote=precomputed,
            )
        take_profit = position.get("take_profit_price_usd")
        if take_profit is not None and quote >= dec(take_profit):
            return self.close_position(
                now=now, exit_reason="TAKE_PROFIT", snapshot=snapshot,
                assessment_id=assessment_id, snapshot_id=snapshot_id,
                signal_reasons=decision_reasons, exit_quote=precomputed,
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
                signal_reasons=list(candidate.reasons),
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
            order["simulated"] = True
            order["execution_label"] = SIMULATION_LABEL
            order["fill_label"] = FILL_SIMULATION_LABEL
            order["pnl_label"] = PNL_SIMULATION_LABEL
        trades = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (safe_limit,)
        )]
        for trade in trades:
            trade["synthetic"] = bool(trade["synthetic"])
            trade["simulated"] = True
            trade["execution_label"] = SIMULATION_LABEL
            trade["pnl_label"] = PNL_SIMULATION_LABEL
        ledger = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM ledger ORDER BY id DESC LIMIT ?", (safe_limit,)
        )]
        for entry in ledger:
            entry["synthetic"] = bool(entry["synthetic"])
            entry["simulated"] = True
            entry["execution_label"] = SIMULATION_LABEL
        return {
            "orders": orders,
            "trades": trades,
            "ledger": ledger,
            "reconciliation": self.reconcile(),
            "simulation_label": SIMULATION_LABEL,
            "pnl_label": PNL_SIMULATION_LABEL,
        }

    def open_position_view(
        self,
        now: datetime,
        latest_price: float | None = None,
        *,
        latest_liquidity: float | None = None,
        estimated_exit_fee_bps: int | None = None,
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
            "estimated_exit_fee_bps": None,
            "fee_model_source": None,
            "fee_treatment": None,
            "estimated_exit_slippage_usd": None,
            "estimated_exit_slippage_bps": None,
            "slippage_model": None,
            "estimated_exit_costs_usd": None,
            "net_liquidation_value_usd": None,
            "net_unrealized_pnl_usd": None,
            "net_unrealized_pnl_pct": None,
            "valuation_status": "UNAVAILABLE",
            "valuation_reason": "NO_FRESH_QUOTE",
            "simulated": True,
            "pnl_label": PNL_SIMULATION_LABEL,
            "cost_scope": dict(PAPER_COST_SCOPE),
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
        fee_bps, fee_model_source, fee_issue = self._fee_assumption(
            estimated_exit_fee_bps, quote_available=self.require_live_quotes
        )
        if fee_issue or fee_bps is None:
            view["valuation_reason"] = fee_issue or "QUOTE_INVALID_FEE_BPS"
            return view
        estimate = self._exit_estimate(
            quote,
            dec(latest_liquidity),
            qty,
            fee_bps=fee_bps,
            fee_model_source=fee_model_source,
            fee_included_in_quote=fee_model_source == QUOTE_FEE_MODEL_SOURCE,
        )
        net_unrealized = money(estimate["net_proceeds_usd"] - cost_basis)
        view.update(
            {
                "latest_liquidity_usd": float(dec(latest_liquidity)),
                "estimated_exit_fee_usd": float(estimate["fee_usd"]),
                "estimated_exit_fee_bps": float(estimate["fee_bps"]),
                "fee_model_source": estimate["fee_model_source"],
                "fee_treatment": estimate["fee_treatment"],
                "estimated_exit_slippage_usd": float(estimate["slippage_usd"]),
                "estimated_exit_slippage_bps": float(estimate["slippage_bps"]),
                "slippage_model": estimate["slippage_model"],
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
            return {
                "available": False,
                "reason": "PORTFOLIO_NOT_INITIALIZED",
                "simulated": True,
                "pnl_label": PNL_SIMULATION_LABEL,
            }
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
                "simulated": True,
                "pnl_label": PNL_SIMULATION_LABEL,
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
                "simulated": True,
                "pnl_label": PNL_SIMULATION_LABEL,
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
            "simulated": True,
            "pnl_label": PNL_SIMULATION_LABEL,
        }

