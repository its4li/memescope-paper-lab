from __future__ import annotations

import asyncio
import csv
import io
from datetime import timedelta
from typing import Any

from memescope.backtest import BacktestEngine
from memescope.config import Config
from memescope.db import Database, json_dumps, json_loads
from memescope.evaluation import build_evaluation_report
from memescope.metrics import compute_metrics
from memescope.models import TokenSnapshot, parse_iso, to_iso, utcnow
from memescope.paper import PaperEngine
from memescope.providers.base import MarketDataProvider
from memescope.providers.demo_history import build_demo_history
from memescope.replay import build_provider_replay_bars
from memescope.risk import RiskEngine
from memescope.scanner import RateLimitExceeded, ScanOutcome, Scanner


class AppServices:
    """Wires the database, provider, engines, and the background scanner task."""

    def __init__(self, config: Config, provider: MarketDataProvider):
        self.config = config
        self.db = Database(config.app.database_path)
        self.provider = provider
        self.risk = RiskEngine(config)
        self.paper = PaperEngine(self.db, config)
        self.scanner = Scanner(
            db=self.db, config=config, provider=provider, risk=self.risk, paper=self.paper
        )
        self.backtester = BacktestEngine(config)
        self._scan_task: asyncio.Task[None] | None = None
        self.paper.ensure_portfolio(utcnow())

    # ---- lifecycle ------------------------------------------------------

    async def start(self) -> None:
        if self._scan_task is None or self._scan_task.done():
            self._scan_task = asyncio.create_task(self._scan_loop(), name="memescope-scan-loop")

    async def stop(self) -> None:
        task = self._scan_task
        self._scan_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _scan_loop(self) -> None:
        interval = max(5, int(self.config.effective_scan_interval_seconds()))
        first_run = True
        while True:
            await asyncio.sleep(1.0 if first_run else interval)
            first_run = False
            try:
                outcome = await self.scanner.run_scan(trigger="auto")
            except RateLimitExceeded:
                continue
            except asyncio.CancelledError:
                raise
            except Exception:  # the loop must survive an unexpected failure
                continue

    async def scan_now(self) -> ScanOutcome:
        return await self.scanner.run_scan(trigger="manual")

    def recover_orphaned_scans(self) -> int:
        """Mark stale RUNNING scans from an interrupted/restarted process as FAILED."""

        cutoff = utcnow() - timedelta(minutes=15)
        with self.db.transaction(immediate=True) as conn:
            cursor = conn.execute(
                """
                UPDATE scans
                SET status = 'FAILED', finished_at = ?, error = 'ORPHANED_RUNNING_SCAN'
                WHERE status = 'RUNNING' AND started_at < ?
                """,
                (to_iso(utcnow()), to_iso(cutoff)),
            )
            return int(cursor.rowcount or 0)

    # ---- helpers --------------------------------------------------------

    @staticmethod
    def _decode_assessment(row: Any) -> dict[str, Any]:
        item = dict(row)
        item["reasons"] = json_loads(item.pop("reasons_json"), [])
        item["breakdown"] = json_loads(item.pop("breakdown_json"), [])
        item["missing_critical"] = json_loads(item.pop("missing_critical_json"), [])
        item["synthetic"] = bool(item["synthetic"])
        payload_json = item.pop("payload_json", None)
        if payload_json:
            item["snapshot"] = json_loads(payload_json, {})
        return item

    def _latest_mark(self, position: dict[str, Any] | None, now) -> dict[str, Any] | None:
        """Latest observation for the open position, only if its price AND liquidity are fresh."""

        if not position:
            return None
        row = self.db.fetchone(
            """
            SELECT payload_json FROM snapshots
            WHERE chain = ? AND token_address = ? AND pair_address = ?
            ORDER BY id DESC LIMIT 1
            """,
            (position["chain"], position["token_address"], position["pair_address"]),
        )
        if not row:
            return None
        try:
            snapshot = TokenSnapshot.model_validate(json_loads(row["payload_json"], {}))
        except Exception:
            return None
        if self.paper.require_live_quotes:
            context = self.paper.fetch_exit_quote(now=now, snapshot=snapshot, position=position)
            if (
                not context.get("ok")
                or context.get("price") is None
                or context.get("liquidity") is None
            ):
                return None
            quote_obj = context.get("quote")
            return {
                "price": float(context["price"]),
                "liquidity": float(context["liquidity"]),
                "observed_at": str(context.get("observed_at")),
                "quote_source": getattr(quote_obj, "provider", "readonly_quote_v2"),
            }
        quote, liquidity, issue = self.paper.fresh_quote(
            snapshot, now,
            expected_chain=position["chain"],
            expected_token_address=position["token_address"],
            expected_pair_address=position["pair_address"],
        )
        if issue or quote is None or liquidity is None:
            return None
        return {
            "price": float(quote),
            "liquidity": float(liquidity),
            "observed_at": to_iso(snapshot.fields["price_usd"].observed_at),
        }

    def _equity_curve(self) -> list[float]:
        """Persisted portfolio-equity series at recorded marks, newest last.

        Every point is cash + net liquidation value of the open position at that
        mark, net of estimated exit costs. Points are only written when a fresh
        mark exists, so gaps mean "no fresh quote", not "zero".
        """

        rows = self.db.fetchall(
            "SELECT equity_usd FROM equity_marks WHERE equity_usd IS NOT NULL ORDER BY id ASC LIMIT 5000"
        )
        return [float(row["equity_usd"]) for row in rows]

    def record_equity_mark(self, now, position_view: dict[str, Any] | None) -> dict[str, Any]:
        """Persist one equity mark for the equity/drawdown series (append-only, de-duplicated).

        The mark is identified by the observation time of the quote it was computed from
        ("FLAT" when no position is open). Repeating the same mark does not add a row.
        """

        if position_view is None:
            return {"recorded": False, "reason": "NO_OPEN_POSITION"}
        equity = self.paper.mark_equity(now, position_view)
        if not equity.get("available"):
            return {"recorded": False, "reason": equity.get("reason") or "NO_FRESH_MARK"}
        mark_key = position_view.get("mark_observed_at") or "FLAT"
        last = self.db.fetchone(
            "SELECT mark_key, equity_usd FROM equity_marks ORDER BY id DESC LIMIT 1"
        )
        if (
            last is not None
            and last["mark_key"] == mark_key
            and abs(float(last["equity_usd"]) - float(equity["equity_usd"])) < 1e-9
        ):
            return {"recorded": False, "reason": "DUPLICATE_MARK"}
        self.db.execute(
            """
            INSERT INTO equity_marks(
                marked_at, mark_key, cash_balance_usd, net_liquidation_value_usd,
                estimated_exit_costs_usd, equity_usd, synthetic
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                to_iso(now),
                str(mark_key),
                float(equity["cash_balance_usd"]),
                float(equity["net_liquidation_value_usd"]),
                float(equity["estimated_exit_costs_usd"]),
                float(equity["equity_usd"]),
                1 if self.provider.synthetic else 0,
            ),
        )
        return {"recorded": True, "equity_usd": equity["equity_usd"]}

    def _decode_scan(self, row: Any) -> dict[str, Any]:
        item = dict(row)
        item["synthetic"] = bool(item["synthetic"])
        item["meta"] = json_loads(item.pop("meta_json"), {})
        return item

    # ---- views ----------------------------------------------------------

    def dashboard(self) -> dict[str, Any]:
        now = utcnow()
        portfolio = self.paper.get_portfolio()
        position_view = self.paper.open_position_view(now, latest_price=None)
        if position_view:
            mark = self._latest_mark(position_view["position"], now)
            if mark:
                position_view = self.paper.open_position_view(
                    now,
                    latest_price=mark["price"],
                    latest_liquidity=mark["liquidity"],
                    quote_observed_at=mark["observed_at"],
                )
        self.record_equity_mark(now, position_view)
        trades = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM trades WHERE status = 'CLOSED' ORDER BY id ASC LIMIT 5000"
        )]
        starting_balance = float(
            portfolio["starting_balance_usd"] if portfolio else self.config.paper.starting_balance_usd
        )
        marks = self._equity_curve()
        equity_curve: list[float] = []
        if marks or trades:
            equity_curve = [starting_balance] + marks
            if not position_view:
                # Flat: cash already holds realized PnL, so it is the equity figure.
                realized_total = sum(float(t.get("realized_pnl_usd") or 0.0) for t in trades)
                equity_curve.append(starting_balance + realized_total)
        metrics = compute_metrics(
            trades,
            starting_balance_usd=starting_balance,
            open_unrealized_pnl_usd=(
                position_view["net_unrealized_pnl_usd"] if position_view else None
            ),
            open_net_unrealized_pnl_usd=(
                position_view["net_unrealized_pnl_usd"] if position_view else None
            ),
            open_gross_unrealized_pnl_usd=(
                position_view["gross_unrealized_pnl_usd"] if position_view else None
            ),
            equity_curve=equity_curve,
            label="PAPER_FORWARD",
        )
        last_scan_row = self.db.fetchone("SELECT * FROM scans ORDER BY id DESC LIMIT 1")
        last_scan = self._decode_scan(last_scan_row) if last_scan_row else None

        recent_errors: list[str] = []
        error_rows = self.db.fetchall(
            "SELECT id, error FROM scans WHERE error IS NOT NULL AND error != '' ORDER BY id DESC LIMIT 5"
        )
        for error_row in error_rows:
            for chunk in str(error_row["error"]).split(" | "):
                if chunk:
                    recent_errors.append(f"scan #{error_row['id']}: {chunk}")

        freshness = self.provider_freshness()
        return {
            "paper_trading_only": True,
            "simulation_label": "SIMULATED_PAPER",
            "pnl_label": "SIMULATED_PAPER_PNL",
            "live_paper": {
                "enabled": bool(self.config.live_paper.enabled),
                "require_order_quotes": bool(self.config.live_paper.require_order_quotes),
                "banner": self.config.live_paper.banner,
                "simulation_label": "SIMULATED_PAPER",
            },
            "synthetic": bool(self.provider.synthetic),
            "demo_mode_label": self.config.app.demo_mode_label if self.provider.synthetic else None,
            "data_mode": self.config.data_mode,
            "provider": {
                "name": self.provider.name,
                "synthetic": bool(self.provider.synthetic),
                "data_label": self.provider_data_label(),
                "discovery_scope": self.provider_discovery_scope(),
                "limits": self.provider_limits(),
            },
            "paper": {
                "starting_balance_usd": float(
                    portfolio["starting_balance_usd"]
                    if portfolio
                    else self.config.paper.starting_balance_usd
                ),
                "cash_balance_usd": portfolio["cash_balance_usd"] if portfolio else None,
                "realized_pnl_usd": portfolio["realized_pnl_usd"] if portfolio else None,
                "metrics": metrics,
            },
            "open_position": position_view,
            "equity": self.paper.mark_equity(now, position_view),
            "last_scan": last_scan,
            "provider_freshness": freshness,
            "provider_status": freshness,
            "recent_errors": recent_errors[:8],
            "reconciliation": self.paper.reconcile(),
            "scan_interval_seconds": self.config.effective_scan_interval_seconds(),
            "stop_loss_check_interval_seconds": self.config.effective_scan_interval_seconds(),
            "stop_loss_check_note": (
                "Stop-loss is checked only at scan/decision times, not continuously. "
                "Price gaps, thin liquidity, failed/blocked sells, or missed scans can move the simulated "
                "exit beyond the threshold before the next check."
            ),
            "stale_after_seconds": self.config.app.stale_after_seconds,
            "limits": {
                "max_open_positions": self.config.paper.max_open_positions,
                "min_score": self.config.paper.min_score,
                "stop_loss_pct": self.config.paper.stop_loss_pct,
                "take_profit_pct": self.config.paper.take_profit_pct,
                "max_position_pct_of_cash": self.config.paper.max_position_pct_of_cash,
                "max_position_pct_of_liquidity": self.config.paper.max_position_pct_of_liquidity,
                "taker_fee_bps": self.config.paper.taker_fee_bps,
                "slippage_bps": self.config.paper.slippage_bps,
                "latency_ms": self.config.paper.latency_ms,
                "notes": self.config.paper.notes,
            },
        }

    def product_readiness(self) -> dict[str, Any]:
        """Summarize actual local data coverage; never probes a provider."""

        now = utcnow()
        latest_scan = self.db.fetchone(
            "SELECT id, status, started_at, finished_at FROM scans ORDER BY id DESC LIMIT 1"
        )
        snapshots: list[TokenSnapshot] = []
        if latest_scan is not None:
            rows = self.db.fetchall(
                "SELECT payload_json FROM snapshots WHERE scan_id = ? AND synthetic = 0 ORDER BY id DESC LIMIT 200",
                (int(latest_scan["id"]),),
            )
            for row in rows:
                try:
                    snapshots.append(TokenSnapshot.model_validate(json_loads(row["payload_json"], {})))
                except Exception:
                    continue

        required_fields = list(self.config.scoring.critical_fields)
        field_coverage: dict[str, dict[str, int | str]] = {}
        for field_name in required_fields:
            available = 0
            for snapshot in snapshots:
                usable, _ = snapshot.field_is_usable(
                    field_name,
                    now,
                    self.config.app.stale_after_seconds,
                    expected_chain=snapshot.chain,
                    expected_token_address=snapshot.token_address,
                    expected_pair_address=snapshot.pair_address,
                )
                available += int(usable)
            field_coverage[field_name] = {
                "status": "AVAILABLE" if available == len(snapshots) and snapshots else (
                    "PARTIAL" if available else "MISSING"
                ),
                "available_snapshots": available,
                "latest_scan_snapshots": len(snapshots),
            }
        fully_ready_candidates = 0
        for snapshot in snapshots:
            all_present = True
            for field_name in required_fields:
                usable, _ = snapshot.field_is_usable(
                    field_name,
                    now,
                    self.config.app.stale_after_seconds,
                    expected_chain=snapshot.chain,
                    expected_token_address=snapshot.token_address,
                    expected_pair_address=snapshot.pair_address,
                )
                if not usable:
                    all_present = False
                    break
            fully_ready_candidates += int(all_present)

        birdeye_holder_field_verified_ever = False
        solana_holder_field_verified_ever = False
        for row in self.db.fetchall(
            "SELECT payload_json FROM snapshots WHERE synthetic = 0 ORDER BY id DESC LIMIT 2000"
        ):
            try:
                payload = json_loads(row["payload_json"], {})
                field = (payload.get("fields") or {}).get("top10_holder_pct") or {}
                if (
                    field.get("source") == "birdeye_holder_wallet"
                    and field.get("verified") is True
                    and isinstance(field.get("raw_hash"), str)
                    and len(field["raw_hash"]) == 64
                ):
                    birdeye_holder_field_verified_ever = True
                evidence = (payload.get("raw") or {}).get("holder_concentration_evidence") or {}
                if (
                    field.get("source") == "configured_rpc"
                    and field.get("verified") is True
                    and evidence.get("status") == "VERIFIED"
                    and isinstance(evidence.get("slot"), int)
                    and isinstance(evidence.get("raw_hash"), str)
                    and len(evidence["raw_hash"]) == 64
                ):
                    solana_holder_field_verified_ever = True
                if birdeye_holder_field_verified_ever and solana_holder_field_verified_ever:
                    break
            except Exception:
                continue

        freshness = self.provider_freshness()
        paper_candidate_count = 0
        if latest_scan is not None:
            candidate_row = self.db.fetchone(
                "SELECT COUNT(*) AS c FROM assessments WHERE scan_id = ? AND synthetic = 0 AND label = 'PAPER_BUY_CANDIDATE'",
                (int(latest_scan["id"]),),
            )
            paper_candidate_count = int(candidate_row["c"]) if candidate_row else 0
        reconciliation = self.paper.reconcile()
        missing_everywhere = [
            name for name, item in field_coverage.items()
            if item["status"] == "MISSING"
        ]
        blockers = [f"CRITICAL_FIELD_MISSING:{name}" for name in missing_everywhere]
        if not snapshots:
            blockers.insert(0, "NO_LIVE_SNAPSHOTS_IN_LATEST_SCAN")
        if freshness.get("synthetic"):
            blockers.insert(0, "CURRENT_PROVIDER_IS_SYNTHETIC")
        elif freshness.get("source_freshness") != "FRESH":
            blockers.insert(0, "LIVE_MARKET_DATA_NOT_FRESH")
        if not self.config.live_paper.enabled:
            blockers.append("LIVE_PAPER_MODE_DISABLED")
        if self.config.live_paper.require_order_quotes and not self.config.quote.enabled:
            blockers.append("REQUIRED_LIVE_QUOTES_DISABLED")
        if paper_candidate_count == 0:
            blockers.append("NO_PAPER_BUY_CANDIDATE_IN_LATEST_SCAN")
        if not reconciliation.get("ok"):
            blockers.append("PAPER_LEDGER_RECONCILIATION_FAILED")

        cfg = self.config.birdeye_holder
        holder_credential_configured = bool(cfg.api_key and cfg.api_key.get_secret_value())
        if birdeye_holder_field_verified_ever:
            holder_entitlement_status = "VERIFIED_BY_SUCCESSFUL_RESPONSE"
        elif not cfg.enabled and not holder_credential_configured:
            holder_entitlement_status = "NOT_CONFIGURED_OPTIONAL"
        else:
            holder_entitlement_status = "UNVERIFIED"
        birdeye = {
            "configured_enabled": bool(cfg.enabled),
            "credential_configured": holder_credential_configured,
            "entitlement_status": holder_entitlement_status,
            "endpoint": "/defi/v3/token/holder",
            "mode": "wallet",
            "expected_cost_cu_per_request": 30,
            "max_requests_per_scan": int(cfg.max_requests_per_scan),
            "monthly_compute_unit_budget": int(cfg.monthly_compute_unit_budget),
            "monthly_usage": self.scanner._holder_monthly_usage(now),
            "note": (
                "Optional enrichment is disabled because no API key is configured; no request or CU is used. "
                "top10_holder_pct remains missing and risk stays fail-closed until another verified source "
                "provides it."
                if not cfg.enabled and not holder_credential_configured and not birdeye_holder_field_verified_ever
                else "Public docs list this endpoint on Standard; this account's entitlement is "
                "unverified until a successful authorized response is observed."
            ),
        }
        top10_holder_source_assessment = {
            "status": "OPT_IN_IMPLEMENTED_FAIL_CLOSED",
            "method": "getProgramAccounts",
            "supply_method": "getTokenSupply",
            "enabled": bool(self.config.mint_authority_rpc.holder_concentration_enabled),
            "verified_response_seen": solana_holder_field_verified_ever,
            "note": (
                "مسیر opt-in بی‌کلید از یک endpoint صریح، getTokenSupply و getProgramAccounts را با "
                "commitment=finalized می‌خواند؛ فقط slotهای دقیقاً برابر و تطبیق جمع raw balanceها "
                "با supply پذیرفته می‌شود. minContextSlot فقط حداقل است و slot بزرگ‌تر پذیرفته نمی‌شود. "
                "پاسخ ناقص، slot متفاوت، supply نامنطبق، mint بومی Wrapped SOL، Token-2022 extension "
                "نامطمئن، timeout یا خطای RPC یعنی UNKNOWN/HOLD. pool/treasury/PDA حذف نمی‌شوند؛ "
                "owner authority معادل هویت انسان نیست."
            ),
        }
        solana_holder_rpc = {
            "configured_enabled": bool(self.config.mint_authority_rpc.holder_concentration_enabled),
            "rpc_endpoint_configured": bool(
                self.config.mint_authority_rpc.enabled and self.config.mint_authority_rpc.url
            ),
            "endpoint": "configured_rpc",
            "commitment": "finalized",
            "slot_policy": "EXACT_EQUAL_CONTEXT_SLOTS_ONLY",
            "raw_supply_reconciliation_required": True,
            "max_mints_per_scan": int(self.config.mint_authority_rpc.holder_max_mints_per_scan),
            "verified_response_seen": solana_holder_field_verified_ever,
            "note": (
                "روشن‌شدن نیازمند URL صریح همان RPC authority است؛ endpoint پیش‌فرض یا کلید ندارد. "
                "فقط MetadataPointer/TokenMetadata در mint و ImmutableOwner در token account مجازند؛ "
                "extensionهای ناشناخته، confidential و withheld-fee رد می‌شوند."
            ),
        }
        rugcheck_holder_source_assessment = {
            "status": "UNSUPPORTED_FAIL_CLOSED",
            "endpoint": "GET /v1/tokens/{mint}/report",
            "holder_basis": "top_20_token_accounts_with_owner",
            "refresh": "paid_only",
            "note": (
                "گزارش عمومی RugCheck فقط ۲۰ token account بزرگ‌تر را مانند getTokenLargestAccounts با owner می‌دهد، "
                "نه فهرست کامل walletها؛ چند account یک owner می‌تواند رتبهٔ top10 wallet را عوض کند. "
                "قاعدهٔ حذف pool/authority/treasury از درصدها مستند نیست. گزارش رایگان تا ۱۰ دقیقه cache می‌شود، "
                "refresh پولی است و زمان/slot snapshot در پاسخ مستند نشده؛ نمونهٔ read-only هم topHolders=null داشت. "
                "پس top10_holder_pct همچنان UNKNOWN/HOLD می‌ماند."
            ),
            "viable_path": (
                "مسیر اختیاری Solana RPC با URL صریح، برابری دقیق slotهای finalized و تطبیق کامل raw supply؛ "
                "یا adapter اختیاری Birdeye در wallet mode پس از کلید مجاز و تأیید entitlement؛ "
                "یا provider ایندکس‌شده‌ای با فهرست کامل walletها، snapshot و قواعد حذف مستند."
            ),
        }
        lp_lock_source_assessment = {
            "status": "NO_SOURCE_MEETS_REQUIRED_CONTRACT",
            "risk_fields": ["lp_lock_verifiable", "lp_locked_usd", "lp_burned_usd"],
            "raydium": {
                "status": "PARTIAL_EVIDENCE_NOT_ACCEPTED",
                "endpoint": "GET https://api-v3.raydium.io/pools/info/ids",
                "supported_burn_and_earn_pool_types": ["CPMM", "CLMM_FULL_RANGE"],
                "reported_signal": "burnPercent",
                "signal_semantics": "share_of_pool_liquidity_locked_via_burn_and_earn",
                "declared_in_pool_info_openapi": False,
                "cache_seconds": 60,
                "documented_typical_staleness": "1-5 minutes",
                "per_record_slot_or_as_of": False,
                "independent_locked_and_burned_usd": False,
            },
            "raydium_lock_program": {
                "status": "ONCHAIN_IDL_ID_KNOWN_BUT_DEPLOYED_LAYOUT_UNPROVEN",
                "program_id": "LockrWmn6K5twhz3y9w1dQERbmgSaRkfnTeTKbpofwE",
                "idl_account": "HzLkUWn57cdtyQNQLJpyu2EPF8qQAiGt4iuiEo1XnEFK",
                "public_source_available": False,
                "on_chain_idl_fetch_documented": True,
                "idl_authority_independent_of_program_upgrade_authority": True,
                "on_chain_idl_verified_against_deployed_bytecode": False,
                "archived_idl_index_lists_lock": False,
                "required_validation": [
                    "pin a layout tied to the exact deployed Lock program bytecode/version, not only its mutable IDL account",
                    "verify lock-account-to-pool/mint relationships and permanent-lock semantics against the deployed program",
                    "enumerate all matching lock/burn accounts at an exact finalized slot with a completeness proof",
                    "derive locked USD and actually burned USD separately without treating escrow-lock as token burn",
                ],
            },
            "lp_mint_zero_supply_route": {
                "status": "REJECTED_AS_IRREVOCABLE_BURN_PROOF",
                "candidate_invariant": "pool_bound_lp_mint_raw_supply_equals_zero",
                "zero_supply_proves": "no LP mint units outstanding at the observed slot only",
                "zero_supply_does_not_prove": "permanent inability to issue LP again or independently valued locked/burned USD",
                "deployed_program_version_verified": False,
                "live_rpc_sample_performed": False,
                "classes": {
                    "raydium_amm_v4": {
                        "program_id": "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",
                        "source_commit": "4287e6fc88afa10554db0e1bfe61704a131b0f10",
                        "pool_lp_mint_field": "AmmInfo.lp_mint",
                        "lp_mint_authority": "AMM authority PDA",
                        "deposit_can_mint_lp": True,
                        "source_url": "https://github.com/raydium-io/raydium-amm/blob/4287e6fc88afa10554db0e1bfe61704a131b0f10/program/src/processor.rs",
                    },
                    "raydium_cpmm": {
                        "program_id": "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",
                        "source_commit": "4de13496fb3d80a69265cc9765f497f13a877908",
                        "pool_lp_mint_field": "PoolState.lp_mint",
                        "lp_mint_authority": "shared CPMM authority PDA",
                        "deposit_can_mint_lp": True,
                        "pool_lp_supply_equals_mint_supply": False,
                        "source_url": "https://github.com/raydium-io/raydium-cp-swap/blob/4de13496fb3d80a69265cc9765f497f13a877908/programs/cp-swap/src/instructions/deposit.rs",
                    },
                    "raydium_clmm_full_range": {
                        "status": "NOT_APPLICABLE",
                        "reason": "Burn & Earn locks a position NFT; a fungible LP-mint zero-supply test is not its position-state proof.",
                    },
                },
                "cpmm_supply_note": "Official CPMM docs distinguish internal PoolState.lp_supply from the LP mint supply; the internal value includes 100 base units that are not minted.",
                "required_before_any_future_acceptance": [
                    "bind the pool state to the LP mint and verify both account owners/program IDs",
                    "read pool state and raw LP mint at the exact same finalized slot",
                    "require raw mint supply zero and mint_authority=None",
                    "attest deployed program version and prove no alternate issuance, re-enable, or withdrawal path",
                    "compute locked and actually burned USD separately from complete pool-specific state",
                ],
            },
            "meteora_dlmm": {
                "status": "PINNED_IDL_LAYOUT_ONLY_DEPLOYMENT_AND_COMPLETENESS_UNPROVEN",
                "program_id": "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",
                "idl_source_url": "https://raw.githubusercontent.com/MeteoraAg/dlmm-sdk/da1ce975d018240c77516cfd4a3f050a94a8c20a/idls/dlmm.json",
                "idl_repository_commit": "da1ce975d018240c77516cfd4a3f050a94a8c20a",
                "idl_sha256": "d624b991bf19d224073e3348743c55ce4eabe7df347119c51ef8d50ba3202ed7",
                "idl_program_version": "0.13.1",
                "sdk_release": "1.9.16",
                "account_discriminators": {
                    "PositionV2": [117, 176, 212, 199, 245, 180, 133, 182],
                    "BinArray": [92, 142, 92, 220, 5, 148, 70, 181],
                    "LbPair": [33, 11, 49, 98, 181, 101, 177, 13],
                },
                "layout_facts": {
                    "PositionV2_prefix_fields": [
                        "lb_pair:pubkey", "owner:pubkey", "liquidity_shares:u128[70]",
                        "reward_infos:UserRewardInfo[70]", "fee_infos:FeeInfo[70]",
                        "lower_bin_id:i32", "upper_bin_id:i32", "last_updated_at:i64",
                        "total_claimed_fee_x_amount:u64", "total_claimed_fee_y_amount:u64",
                        "total_claimed_rewards:u64[2]", "operator:pubkey", "lock_release_point:u64",
                    ],
                    "PositionV2_dynamic_extension": "PositionBinData records beyond the inline 70 bins; docs allow positions up to 1400 bins",
                    "legacy_Position_type_in_pinned_idl": False,
                    "BinArray_fields": ["index:i64", "version:u8", "padding:u8[7]", "lb_pair:pubkey", "bins:Bin[70]"],
                    "Bin_liquidity_supply_type": "u128",
                    "documented_bin_array_versions": ["V0", "V1", "V2"],
                    "lock_release_point_unit": "pool-dependent slot or timestamp; exact mapping must be tied to deployed program semantics",
                },
                "get_program_accounts_has_pagination_or_completeness_marker": False,
                "deployed_program_version_verified": False,
                "documented_position_fields": [
                    "PositionV2.lb_pair", "PositionV2.owner", "PositionV2.liquidity_shares",
                    "PositionV2.lock_release_point", "BinArray.bins[].liquidity_supply",
                ],
                "documented_pool_wide_positions_api": False,
                "required_validation": [
                    "attest the pinned IDL/layout to the exact deployed program version and support legacy Position plus dynamic PositionV2 records",
                    "enumerate all positions, BinArrays, and bitmap-extension state with a source-level completeness marker or equivalent proof",
                    "require exact equal finalized context slots and reconcile every per-bin position share with BinArray liquidity_supply",
                    "resolve lock_release_point units/active state from deployed semantics and compute locked versus actually burned USD separately",
                ],
            },
            "note": (
                "Raydium مستنداً burnPercent را سهم قفل‌شده از راه Burn & Earn می‌داند، اما این فیلد در OpenAPI همان endpoint نیست؛ "
                "پاسخ زمان/slot رکوردی ندارد، endpoint تا ۶۰ ثانیه cache می‌شود و مستند کلی API از stale بودن معمول ۱ تا ۵ دقیقه می‌گوید. "
                "مبلغ مستقل lock و burn هم برنمی‌گردد. Raydium شناسهٔ برنامه و حساب IDL را منتشر کرده، ولی source عمومی ندارد؛ "
                "IDL درون‌زنجیره‌ای از authority جدا از upgrade authority قابل‌تغییر است و به‌تنهایی layout bytecode فعلی را ثابت نمی‌کند. "
                "مسیر پیشنهادی صفر بودن supply خام LP mint هم رد شد: در AMM v4 و CPMM اختیار mint دست PDA برنامه است و دستور Deposit می‌تواند LP جدید بسازد؛ "
                "در CPMM مقدار داخلی lp_supply نیز با supply mint یکی نیست. بنابراین supply صفر فقط نبود واحد در همان slot را نشان می‌دهد، نه burn دائمی؛ "
                "برای این نتیجه RPC نمونه لازم نبود و lp_burned_usd از این سیگنال صفر یا تأییدشده نمی‌شود. "
                "برای Meteora، IDL پین‌شدهٔ SDK در commit ثابت، program ID و discriminator/ترتیب فیلدهای PositionV2/BinArray را می‌دهد، "
                "اما نسخهٔ deployed را attest نمی‌کند؛ در همان IDL نوع legacy Position نیست و PositionV2 می‌تواند دادهٔ پویا فراتر از ۷۰ bin داشته باشد. "
                "getProgramAccounts هم pagination یا marker کامل‌بودن ندارد؛ تراز shares با liquidity_supply یک consistency check است، نه گواهی مستقل source/layout/response. "
                "واحد lock_release_point وابسته به pool است و mapping باید از semantics همان bytecode تأیید شود. پس هر سه فیلد LP همچنان UNKNOWN/HOLD هستند."
            ),
        }
        unique_wallet_source_assessment = {
            "status": "INSUFFICIENT_FAIL_CLOSED",
            "geckoterminal": {
                "endpoint": "GET pool trades",
                "unpaginated_max_trades_in_24h": 300,
                "pagination_entitlement": "Analyst+",
                "actor_field": "tx_from_address",
                "actor_field_semantics": "transaction_sender_not_verified_end_user_wallet",
            },
            "signature_indexer": {
                "status": "BLOCKED_ON_HISTORY_COMPLETENESS_AND_ACTOR_DECODE",
                "signature_page_max": 1000,
                "pagination_cursor": "before",
                "block_time_nullable": True,
                "transaction_response_can_be_null": True,
                "transaction_meta_can_be_null": True,
                "inner_instructions_can_be_null": True,
                "documented_history_completeness_guarantee": False,
                "standard_completeness_or_truncation_marker": False,
                "actual_dex_actor_decode_implemented": False,
                "required_contract": [
                    "an archival endpoint/source contract with complete finalized coverage of the exact 24-hour window and an explicit end/completeness marker",
                    "non-null slot/time and transaction metadata for every signature, with no pagination or transaction-fetch gaps",
                    "decode every supported DEX swap instruction/version and identify the actual trader authority, not fee payer/sender",
                    "fail closed on gaps, nulls, unknown versions, or ambiguous actors",
                ],
            },
            "note": (
                "GeckoTerminal بدون cursor فقط تا ۳۰۰ معاملهٔ ۲۴ساعته را می‌دهد؛ cursor/per_page به Analyst+ نیاز دارد و "
                "tx_from_address طبق schema فقط transaction sender است. RPC خام هم wallet trader را decode نمی‌کند؛ "
                "getSignaturesForAddress صفحه‌های حداکثر ۱۰۰۰تایی با before دارد، ولی قرارداد استاندارد نه تضمین archive/کامل‌بودن تاریخچه می‌دهد و نه marker gap/truncation؛ "
                "blockTime، getTransaction یا meta/innerInstructions نیز می‌توانند null باشند. تا وقتی منبع complete-window و decoder نسخه‌دار actor واقعی فراهم نشود، unique_wallets محاسبه نمی‌شود."
            ),
        }
        wash_trade_source_assessment = {
            "status": "HEURISTIC_INPUT_UNAVAILABLE_FAIL_CLOSED",
            "proof_claimed": False,
            "required_contract": [
                "complete trade window with provenance and no pagination gaps",
                "actual DEX-specific swap actor, not only transaction sender or fee payer",
                "versioned and explicit repeat-ratio formula with documented heuristic limits",
            ],
            "note": (
                "واش‌ترید با یک count یا تکرار transaction sender اثبات نمی‌شود. این فیلد فقط می‌تواند یک heuristic قابل‌بازتولید باشد؛ "
                "تا وقتی دادهٔ کاملِ actor-level و فرمول ثابت و نسخه‌دار وجود ندارد، wash_trade_repeat_ratio برابر UNKNOWN/HOLD می‌ماند."
            ),
        }
        return {
            "ready_for_live_paper_entries": bool(
                not blockers and fully_ready_candidates > 0 and paper_candidate_count > 0
            ),
            "status": "READY" if not blockers and fully_ready_candidates > 0 else "BLOCKED_ON_DATA",
            "mode": "LIVE_MARKET_DATA_SIMULATED_PAPER_ONLY",
            "real_trading_enabled": False,
            "live_market_data": freshness,
            "latest_scan": dict(latest_scan) if latest_scan is not None else None,
            "critical_fields_required": required_fields,
            "critical_field_coverage": field_coverage,
            "fully_ready_candidates_in_latest_scan": fully_ready_candidates,
            "paper_buy_candidates_in_latest_scan": paper_candidate_count,
            "blockers": blockers,
            "birdeye_holder": birdeye,
            "solana_holder_rpc": solana_holder_rpc,
            "top10_holder_source_assessment": top10_holder_source_assessment,
            "rugcheck_holder_source_assessment": rugcheck_holder_source_assessment,
            "lp_lock_source_assessment": lp_lock_source_assessment,
            "unique_wallet_source_assessment": unique_wallet_source_assessment,
            "wash_trade_source_assessment": wash_trade_source_assessment,
            "paper_simulation": {
                "enabled": bool(self.config.live_paper.enabled),
                "quote_enabled": bool(self.config.quote.enabled),
                "requires_live_quotes": bool(self.config.live_paper.require_order_quotes),
                "fee_bps_assumption": float(self.config.paper.taker_fee_bps),
                "slippage_bps_assumption": float(self.config.paper.slippage_bps),
                "fee_slippage_calibrated_to_real_fills": False,
                "network_cost_usd_included": False,
                "ledger_reconciliation": reconciliation,
            },
            "note": (
                "Readiness reads only local SQLite state and configuration; it performs no provider/RPC calls. "
                "Missing critical inputs remain UNKNOWN/HOLD; no risk gate is relaxed."
            ),
        }

    def provider_data_label(self) -> str:
        return "SYNTHETIC_FIXTURE" if self.provider.synthetic else "LIVE_PROVIDER_DATA"

    def provider_freshness(self) -> dict[str, Any]:
        now = utcnow()
        synthetic_flag = 1 if self.provider.synthetic else 0
        snapshot_source = "synthetic_fixture" if self.provider.synthetic else self.provider.name
        latest_row = self.db.fetchone(
            "SELECT MAX(observed_at) AS latest FROM snapshots WHERE source = ? AND synthetic = ?",
            (snapshot_source, synthetic_flag),
        )
        latest = latest_row["latest"] if latest_row else None
        age_seconds: int | None = None
        if latest:
            try:
                age_seconds = max(0, int((now - parse_iso(latest)).total_seconds()))
            except ValueError:
                age_seconds = None
        window_start = to_iso(now - timedelta(seconds=60))
        requests_row = self.db.fetchone(
            "SELECT COUNT(*) AS c FROM provider_requests WHERE provider = ? AND requested_at > ?",
            (self.provider.name, window_start),
        )
        max_requests = (
            int(self.config.app.max_requests_per_minute)
            if self.provider.synthetic
            else min(
                int(self.config.app.max_requests_per_minute),
                int(
                    getattr(
                        self.provider,
                        "max_requests_per_minute",
                        self.config.dexscreener.max_requests_per_minute,
                    )
                ),
            )
        )
        last_scan_row = self.db.fetchone(
            """
            SELECT finished_at, started_at, status, error, tokens_seen, meta_json
            FROM scans WHERE provider = ? AND synthetic = ? ORDER BY id DESC LIMIT 1
            """,
            (self.provider.name, synthetic_flag),
        )
        last_success_row = self.db.fetchone(
            """
            SELECT finished_at FROM scans
            WHERE provider = ? AND synthetic = ? AND status = 'COMPLETED' AND finished_at IS NOT NULL
            ORDER BY id DESC LIMIT 1
            """,
            (self.provider.name, synthetic_flag),
        )
        last_error_row = self.db.fetchone(
            """
            SELECT finished_at, started_at, error FROM scans
            WHERE provider = ? AND synthetic = ? AND error IS NOT NULL AND error != ''
            ORDER BY id DESC LIMIT 1
            """,
            (self.provider.name, synthetic_flag),
        )
        snapshot_count = int(
            self.db.fetchone(
                "SELECT COUNT(*) AS c FROM snapshots WHERE source = ? AND synthetic = ?",
                (snapshot_source, synthetic_flag),
            )["c"]
        )
        raw_count = int(
            self.db.fetchone(
                "SELECT COUNT(*) AS c FROM provider_raw_responses WHERE provider = ? AND synthetic = ?",
                (self.provider.name, synthetic_flag),
            )["c"]
        )
        ohlcv_count = int(
            self.db.fetchone(
                "SELECT COUNT(*) AS c FROM ohlcv_candles WHERE provider = ? AND synthetic = ?",
                (self.provider.name, synthetic_flag),
            )["c"]
        )
        discovery_count = int(
            self.db.fetchone(
                "SELECT COUNT(*) AS c FROM pool_discovery WHERE synthetic = ?",
                (synthetic_flag,),
            )["c"]
        )
        scan_count = int(
            self.db.fetchone(
                "SELECT COUNT(*) AS c FROM scans WHERE provider = ? AND synthetic = ?",
                (self.provider.name, synthetic_flag),
            )["c"]
        )
        pending_queue_count = int(
            self.db.fetchone(
                """
                SELECT COUNT(*) AS c FROM pool_evaluation_queue
                WHERE provider = ? AND synthetic = ? AND status = 'PENDING'
                """,
                (self.provider.name, synthetic_flag),
            )["c"]
        )
        last_scan_meta = json_loads(last_scan_row["meta_json"], {}) if last_scan_row is not None else {}
        last_scan_coverage = (
            last_scan_meta.get("coverage")
            if isinstance(last_scan_meta, dict) and isinstance(last_scan_meta.get("coverage"), dict)
            else {}
        )
        is_stale = latest is None or age_seconds is None or age_seconds > self.config.app.stale_after_seconds
        source_freshness = "NO_DATA" if latest is None else ("STALE" if is_stale else "FRESH")
        last_error = None
        last_error_at = None
        if last_error_row is not None:
            raw_error = " | ".join(
                chunk for chunk in str(last_error_row["error"]).split(" | ") if chunk
            )
            last_error = " ".join(raw_error.split())[:300] or None
            last_error_at = last_error_row["finished_at"] or last_error_row["started_at"]
        last_attempt_at = (
            (last_scan_row["finished_at"] or last_scan_row["started_at"])
            if last_scan_row is not None
            else None
        )
        last_success_at = last_success_row["finished_at"] if last_success_row is not None else None
        coverage_note = (
            "SYNTHETIC_FIXTURE: latest pools returned by provider are deterministic demo fixtures; "
            "not live market data and not a complete Solana pool feed."
            if self.provider.synthetic
            else "latest pools returned by provider (first page only, up to 20 pools, recent 48h "
            "window); not complete Solana coverage."
        )
        return {
            "provider": self.provider.name,
            "synthetic": bool(self.provider.synthetic),
            "data_label": self.provider_data_label(),
            "latest_snapshot_at": latest,
            "latest_observation_at": latest,
            "age_seconds": age_seconds,
            "is_stale": is_stale,
            "source_freshness": source_freshness,
            "stale_after_seconds": self.config.app.stale_after_seconds,
            "max_requests_per_minute": max_requests,
            "recent_provider_requests": int(requests_row["c"]) if requests_row is not None else 0,
            "scan_interval_seconds": self.config.effective_scan_interval_seconds(),
            "discovery_scope": self.provider_discovery_scope(),
            "last_attempt_at": last_attempt_at,
            "last_success_at": last_success_at,
            "last_error_at": last_error_at,
            "last_error": last_error,
            "last_scan_returned_count": (
                int(last_scan_coverage.get("returned"))
                if isinstance(last_scan_coverage.get("returned"), int)
                else (int(last_scan_row["tokens_seen"]) if last_scan_row is not None else None)
            ),
            "last_scan_evaluated_count": (
                int(last_scan_coverage.get("evaluated"))
                if isinstance(last_scan_coverage.get("evaluated"), int)
                else (int(last_scan_row["tokens_seen"]) if last_scan_row is not None else None)
            ),
            "last_scan_queued_count": (
                int(last_scan_coverage.get("queued"))
                if isinstance(last_scan_coverage.get("queued"), int)
                else 0
            ),
            "last_scan_excluded_count": (
                int(last_scan_coverage.get("excluded"))
                if isinstance(last_scan_coverage.get("excluded"), int)
                else 0
            ),
            "pending_evaluation_count": pending_queue_count,
            "record_count": snapshot_count,
            "record_counts": {
                "snapshots": snapshot_count,
                "discovered_pools": discovery_count,
                "raw_responses": raw_count,
                "ohlcv_candles": ohlcv_count,
                "scans": scan_count,
            },
            "coverage_note": coverage_note,
        }

    def provider_discovery_scope(self) -> str:
        if self.provider.synthetic:
            return "synthetic_fixtures_not_market_data"
        if getattr(self.provider, "name", "") == "geckoterminal_keyless":
            return "first_page_latest_solana_pools_not_complete_coverage"
        if getattr(self.provider, "name", "") == "dexscreener_readonly":
            return "query_based_search_results_not_global_new_pool_feed"
        return "configured_provider_limited_coverage"

    def provider_limits(self) -> dict[str, Any]:
        limits: dict[str, Any] = {
            "provider": self.provider.name,
            "synthetic": bool(self.provider.synthetic),
            "planned_requests_per_scan": int(getattr(self.provider, "planned_requests", 1) or 1),
            "max_requests_per_minute": getattr(self.provider, "max_requests_per_minute", self.config.app.max_requests_per_minute),
            "max_tokens_per_scan": int(self.config.app.max_tokens_per_scan),
            "max_queue_size": int(self.config.app.max_queue_size),
        }
        if self.config.data_mode == "geckoterminal":
            gecko = self.config.geckoterminal
            limits.update(
                {
                    "page": gecko.page,
                    "max_pools_per_page": gecko.max_pools_per_page,
                    "new_pools_window_hours": 48,
                    "ohlcv_pools_per_scan": gecko.ohlcv_pools_per_scan,
                    "ohlcv_timeframe": gecko.ohlcv_timeframe,
                    "ohlcv_aggregate": gecko.ohlcv_aggregate,
                    "ohlcv_limit": gecko.ohlcv_limit,
                    "refresh_seconds": gecko.refresh_seconds,
                    "planned_requests_include_retries": gecko.planned_requests_per_fetch,
                    "max_retries": gecko.max_retries,
                }
            )
        return limits

    def token_table(self, limit: int = 200) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        rows = self.db.fetchall(
            """
            SELECT a.*, s.source, s.observed_at, s.fetched_at, s.payload_json
            FROM assessments a JOIN snapshots s ON s.id = a.snapshot_id
            WHERE a.id IN (
                SELECT MAX(id) FROM assessments GROUP BY chain, pair_address
            )
            ORDER BY a.id DESC LIMIT ?
            """,
            (safe_limit,),
        )
        return [self._decode_assessment(row) for row in rows]

    def assessments_for_pair(self, pair_address: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM assessments WHERE pair_address = ? ORDER BY id DESC LIMIT ?",
            (pair_address, max(1, min(int(limit), 200))),
        )
        return [self._decode_assessment(row) for row in rows]

    def scan_history(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM scans ORDER BY id DESC LIMIT ?", (max(1, min(limit, 100)),)
        )
        return [self._decode_scan(row) for row in rows]

    def journal(self, limit: int = 200) -> dict[str, Any]:
        return self.paper.journal(limit=limit)

    def manual_close(self, confirm: str) -> dict[str, Any]:
        if confirm != "CLOSE PAPER POSITION":
            raise ValueError("Confirmation phrase does not match")
        opened = self.paper.get_open_position()
        if not opened:
            return {"ok": False, "status": "REJECTED", "reason": "NO_OPEN_PAPER_POSITION"}
        position = opened["position"]
        snapshot_row = self.db.fetchone(
            "SELECT id, payload_json FROM snapshots WHERE chain = ? AND token_address = ? AND pair_address = ? ORDER BY id DESC LIMIT 1",
            (position["chain"], position["token_address"], position["pair_address"]),
        )
        snapshot = None
        snapshot_id = None
        if snapshot_row:
            snapshot = TokenSnapshot.model_validate(json_loads(snapshot_row["payload_json"], {}))
            snapshot_id = int(snapshot_row["id"])
        result = self.paper.close_position(
            now=utcnow(), exit_reason="USER_PAPER_CLOSE", snapshot=snapshot, snapshot_id=snapshot_id
        )
        return result.serializable()

    def _persist_backtest_report(self, report: dict[str, Any]) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO backtest_runs(
                    started_at, finished_at, mode, data_source, synthetic, reconciled,
                    params_json, metrics_json, ledger_json, trades_json, orders_json,
                    decisions_json, coverage_json, assumptions_json, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report["started_at"], report["finished_at"], report["mode"], report["data_source"],
                    1 if report["synthetic"] else 0, 1 if report["reconciled"] else 0,
                    json_dumps(report["params"]), json_dumps(report["metrics"]),
                    json_dumps(report["ledger"]), json_dumps(report["trades"]),
                    json_dumps(report["orders"]), json_dumps(report["decisions"]),
                    json_dumps(report["coverage"]), json_dumps(report["assumptions"]),
                    report["note"],
                ),
            )

    def run_backtest(self) -> dict[str, Any]:
        report = self.backtester.run(build_demo_history(bars=120))
        self._persist_backtest_report(report)
        return report

    def run_provider_replay(self, now=None) -> dict[str, Any]:
        """Point-in-time paper replay over locally stored provider snapshots + OHLCV.

        Each bar is admitted only when its OHLCV bucket is complete at the decision
        time and its original local observed_at is at or before that decision time.
        Discovery fields must come from a local snapshot observed at/before the bar
        time; OHLCV never creates a discovery record. Candles lacking local
        availability timestamps are treated as retrospective-only and skipped.
        Entries/exits use next-bar opens / intrabar levels as modeled assumptions,
        not guaranteed executable prices.
        """

        replay_as_of = utcnow() if now is None else now
        snapshot_rows = self.db.fetchall(
            "SELECT payload_json FROM snapshots WHERE synthetic = 0 ORDER BY observed_at ASC, id ASC LIMIT 5000"
        )
        discoveries: list[TokenSnapshot] = []
        parse_errors: list[str] = []
        for row in snapshot_rows:
            try:
                discoveries.append(TokenSnapshot.model_validate(json_loads(row["payload_json"], {})))
            except Exception:
                parse_errors.append("STORED_SNAPSHOT_INVALID_SKIPPED")
        candle_rows = self.db.fetchall(
            """
            SELECT c.*, r.sha256 AS raw_hash, r.endpoint AS raw_endpoint
            FROM ohlcv_candles c
            LEFT JOIN provider_raw_responses r ON r.id = c.raw_response_id
            WHERE c.synthetic = 0
            ORDER BY c.candle_at ASC, c.id ASC LIMIT 20000
            """
        )
        candles: list[dict[str, Any]] = []
        for row in candle_rows:
            item = dict(row)
            item["raw_hash"] = item.get("raw_hash")
            item["endpoint"] = item.get("raw_endpoint")
            candles.append(item)
        bars, replay_errors = build_provider_replay_bars(
            chain="solana",
            discoveries=discoveries,
            candles=candles,
            replay_as_of=replay_as_of,
        )
        errors = parse_errors + replay_errors
        if not bars:
            detail = "; ".join(errors[:5]) if errors else "no stored provider snapshots and OHLCV"
            raise ValueError(f"No provider replay bars available: {detail}")
        report = self.backtester.run(bars, allow_provider_history=True)
        report["coverage"]["replay_error_count"] = len(errors)
        report["coverage"]["replay_errors"] = errors[:100]
        report["coverage"]["replay_as_of"] = to_iso(replay_as_of)
        report["coverage"]["availability_policy"] = (
            "OHLCV_LOCAL_OBSERVED_AT_LTE_DECISION_TIME_AND_BUCKET_COMPLETE"
        )
        report["coverage"]["retrospective_candles_skipped"] = sum(
            1 for error in errors if "RETROSPECTIVE" in error
        )
        self._persist_backtest_report(report)
        return report

    def _latest_fresh_mark(self, now):
        position_view = self.paper.open_position_view(now, latest_price=None)
        if not position_view:
            return None, None
        mark = self._latest_mark(position_view["position"], now)
        if mark:
            position_view = self.paper.open_position_view(
                now,
                latest_price=mark["price"],
                latest_liquidity=mark["liquidity"],
                quote_observed_at=mark["observed_at"],
            )
        return position_view, mark

    def _data_sources(self) -> list[dict[str, Any]]:
        sources: dict[tuple[str, bool], dict[str, Any]] = {}

        def bucket(source: str, synthetic: bool) -> dict[str, Any]:
            key = (source, bool(synthetic))
            if key not in sources:
                sources[key] = {
                    "source": source,
                    "synthetic": bool(synthetic),
                    "snapshot_count": 0,
                    "raw_response_count": 0,
                    "ohlcv_candle_count": 0,
                }
            return sources[key]

        for row in self.db.fetchall("SELECT source, synthetic, COUNT(*) AS c FROM snapshots GROUP BY source, synthetic"):
            bucket(str(row["source"]), bool(row["synthetic"]))["snapshot_count"] = int(row["c"])
        for row in self.db.fetchall("SELECT provider, synthetic, COUNT(*) AS c FROM provider_raw_responses GROUP BY provider, synthetic"):
            bucket(str(row["provider"]), bool(row["synthetic"]))["raw_response_count"] = int(row["c"])
        for row in self.db.fetchall("SELECT provider, synthetic, COUNT(*) AS c FROM ohlcv_candles GROUP BY provider, synthetic"):
            bucket(str(row["provider"]), bool(row["synthetic"]))["ohlcv_candle_count"] = int(row["c"])
        return [sources[key] for key in sorted(sources, key=lambda item: (item[0], item[1]))]

    def _evaluation_candidates(self) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            """
            SELECT d.chain, d.pool_address, d.token_address, d.quote_token_address, d.symbol, d.name,
                   d.first_provider, d.last_provider, d.first_seen_at, d.last_seen_at,
                   d.source_created_at, d.synthetic,
                   a.id AS assessment_id, a.assessed_at, a.score, a.label, a.reasons_json,
                   a.missing_critical_json, a.data_age_seconds,
                   (SELECT COUNT(*) FROM assessments a2
                     WHERE a2.chain = d.chain AND a2.pair_address = d.pool_address) AS assessment_count,
                   EXISTS(SELECT 1 FROM trades t
                     WHERE t.chain = d.chain AND t.pair_address = d.pool_address) AS traded
            FROM pool_discovery d
            LEFT JOIN assessments a ON a.id = (
                SELECT MAX(a3.id) FROM assessments a3
                WHERE a3.chain = d.chain AND a3.pair_address = d.pool_address
            )
            ORDER BY d.first_seen_at ASC, d.pool_address ASC
            """
        )
        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            reasons = json_loads(item.pop("reasons_json", None), [])
            missing = json_loads(item.pop("missing_critical_json", None), [])
            label = item.get("label") or "NOT_ASSESSED"
            items.append(
                {
                    **item,
                    "label": label,
                    "reasons": reasons or [],
                    "missing_critical": missing or [],
                    "synthetic": bool(item.get("synthetic")),
                    "traded": bool(item.get("traded")),
                    "assessment_count": int(item.get("assessment_count") or 0),
                }
            )
        return items

    def _visible_scan_errors(self) -> list[str]:
        rows = self.db.fetchall(
            "SELECT id, error FROM scans WHERE error IS NOT NULL AND error != '' ORDER BY id DESC LIMIT 20"
        )
        errors: list[str] = []
        for row in rows:
            for chunk in str(row["error"]).split(" | "):
                if chunk:
                    errors.append(f"scan #{row['id']}: {chunk}")
        return errors

    def run_evaluation(self, now=None) -> dict[str, Any]:
        """Build and persist a cautious forward-paper evaluation report."""

        generated_at = utcnow() if now is None else now
        portfolio = self.paper.get_portfolio()
        starting_balance = float(
            portfolio["starting_balance_usd"] if portfolio else self.config.paper.starting_balance_usd
        )
        closed_trades = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM trades WHERE status = 'CLOSED' ORDER BY id ASC LIMIT 5000"
        )]
        opened = self.paper.get_open_position()
        open_trade = dict(opened["trade"]) if opened and opened.get("trade") else None
        open_view, _ = self._latest_fresh_mark(generated_at)
        marks = self._equity_curve()
        if marks:
            equity_curve: list[float] = [starting_balance] + marks
            current = self.paper.mark_equity(generated_at, open_view)
            if current.get("available"):
                equity_curve.append(float(current["equity_usd"]))
        else:
            equity_curve = [starting_balance]
            running = [starting_balance]
            for trade in closed_trades:
                running[0] += float(trade.get("realized_pnl_usd") or 0.0)
                equity_curve.append(round(running[0], 8))
            if open_trade is not None:
                current = self.paper.mark_equity(generated_at, open_view)
                if current.get("available"):
                    equity_curve.append(float(current["equity_usd"]))
        discoveries = [dict(row) for row in self.db.fetchall("SELECT * FROM pool_discovery ORDER BY first_seen_at ASC")]
        candle_rows = self.db.fetchall(
            """
            SELECT c.*, r.sha256 AS raw_hash, r.endpoint AS raw_endpoint
            FROM ohlcv_candles c
            LEFT JOIN provider_raw_responses r ON r.id = c.raw_response_id
            ORDER BY c.candle_at ASC, c.id ASC LIMIT 50000
            """
        )
        candles: list[dict[str, Any]] = []
        for row in candle_rows:
            item = dict(row)
            item["raw_hash"] = item.get("raw_hash")
            item["endpoint"] = item.get("raw_endpoint")
            candles.append(item)
        candidates = self._evaluation_candidates()
        sources = self._data_sources()
        report = build_evaluation_report(
            config=self.config,
            generated_at=generated_at,
            closed_trades=closed_trades,
            open_trade=open_trade,
            open_position_view=open_view,
            equity_curve=equity_curve,
            discoveries=discoveries,
            candles=candles,
            candidates=candidates,
            sources=sources,
            scan_errors=self._visible_scan_errors(),
        )
        data_source = "+".join(sorted({src["source"] for src in sources})) or "none"
        with self.db.transaction(immediate=True) as conn:
            cursor = conn.execute(
                """
                INSERT INTO evaluation_runs(
                    run_at, data_source, synthetic, mixed_sources, rules_hash, report_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    report["generated_at"], data_source,
                    1 if report["synthetic"] else 0,
                    1 if report["mixed_sources"] else 0,
                    report["rules"]["hash"], json_dumps(report),
                ),
            )
            report["evaluation_id"] = int(cursor.lastrowid)
        return report

    def last_evaluation(self) -> dict[str, Any] | None:
        row = self.db.fetchone("SELECT * FROM evaluation_runs ORDER BY id DESC LIMIT 1")
        if not row:
            return None
        report = json_loads(row["report_json"], {})
        report["evaluation_id"] = int(row["id"])
        return report

    def last_backtest(self) -> dict[str, Any] | None:
        row = self.db.fetchone("SELECT * FROM backtest_runs ORDER BY id DESC LIMIT 1")
        if not row:
            return None
        item = dict(row)
        item["synthetic"] = bool(item["synthetic"])
        item["reconciled"] = bool(item["reconciled"])
        for key in ("params", "metrics", "ledger", "trades", "orders", "decisions", "coverage", "assumptions"):
            item[key] = json_loads(
                item.pop(f"{key}_json"),
                {} if key in {"params", "metrics", "coverage"} else [],
            )
        return item

    def export_json(self) -> dict[str, Any]:
        return {
            "exported_at": utcnow().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "paper_trading_only": True,
            "demo_label": self.config.app.demo_mode_label if self.provider.synthetic else None,
            "synthetic": bool(self.provider.synthetic),
            "dashboard": self.dashboard(),
            "tokens": self.token_table(limit=500),
            "journal": self.journal(limit=1000),
            "backtest": self.last_backtest(),
            "evaluation": self.last_evaluation(),
            "limitations": [
                "Paper trading only. No code path can submit a real blockchain transaction.",
                "Demo mode uses SYNTHETIC fixtures, not live market data.",
                "Metrics are descriptive statistics of a small simulated sample, never a forecast.",
            ],
        }

    @staticmethod
    def _csv_safe(value: Any) -> Any:
        if isinstance(value, str) and value[:1] in {"=", "+", "-", "@", "\t", "\r"}:
            return "'" + value
        return value

    def export_csv(self) -> str:
        trades = [dict(row) for row in self.db.fetchall("SELECT * FROM trades ORDER BY id ASC")]
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        if trades:
            headers = list(trades[0].keys())
            writer.writerow(headers)
            for trade in trades:
                writer.writerow([self._csv_safe(trade.get(key)) for key in headers])
        else:
            writer.writerow(["message", "synthetic", "paper_trading_only"])
            writer.writerow(["no paper trades yet", "true", "true"])
        return buffer.getvalue()

    def export_tokens_csv(self) -> str:
        tokens = self.token_table(limit=500)
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        headers = [
            "assessment_id", "symbol", "chain", "token_address", "pair_address", "score", "label",
            "synthetic", "source", "assessed_at", "data_age_seconds", "reasons", "breakdown",
            "missing_critical", "snapshot",
        ]
        writer.writerow(headers)
        for token in tokens:
            writer.writerow([
                self._csv_safe(token.get("assessment_id")),
                self._csv_safe(token.get("symbol")),
                self._csv_safe(token.get("chain")),
                self._csv_safe(token.get("token_address")),
                self._csv_safe(token.get("pair_address")),
                token.get("score"),
                self._csv_safe(token.get("label")),
                "true" if token.get("synthetic") else "false",
                self._csv_safe(token.get("source")),
                self._csv_safe(token.get("assessed_at")),
                token.get("data_age_seconds"),
                json_dumps(token.get("reasons", [])),
                json_dumps(token.get("breakdown", [])),
                json_dumps(token.get("missing_critical", [])),
                json_dumps(token.get("snapshot", {})),
            ])
        return buffer.getvalue()

    def export_ledger_csv(self) -> str:
        rows = self.db.fetchall("SELECT * FROM ledger ORDER BY id ASC")
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        headers = [
            "id", "created_at", "entry_type", "order_id", "trade_id",
            "cash_delta_usd", "balance_after_usd", "memo", "synthetic",
        ]
        writer.writerow(headers)
        for row in rows:
            item = dict(row)
            writer.writerow([self._csv_safe(item.get(key)) for key in headers])
        return buffer.getvalue()
