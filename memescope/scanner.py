from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from memescope.config import Config
from memescope.db import Database, json_dumps, json_loads
from memescope.models import RiskDecision, TokenSnapshot, ensure_utc, to_iso
from memescope.paper import PaperEngine
from memescope.providers.base import MarketDataProvider, ProviderBatch, ProviderError
from memescope.risk import RiskEngine

logger = logging.getLogger("memescope.scanner")


class RateLimitExceeded(RuntimeError):
    pass


@dataclass
class ScanOutcome:
    scan_id: int | None
    status: str
    trigger: str
    provider: str
    synthetic: bool
    tokens_seen: int = 0
    passed: int = 0
    held: int = 0
    rejected: int = 0
    errors: list[str] = field(default_factory=list)
    paper_results: list[dict[str, Any]] = field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None

    def serializable(self) -> dict[str, Any]:
        return {
            "scan_id": self.scan_id,
            "status": self.status,
            "trigger": self.trigger,
            "provider": self.provider,
            "synthetic": self.synthetic,
            "tokens_seen": self.tokens_seen,
            "passed": self.passed,
            "held": self.held,
            "rejected": self.rejected,
            "errors": self.errors,
            "paper_results": self.paper_results,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class Scanner:
    """Rate-limited scan coordinator with a database lease against duplicate scanners."""

    LEASE_NAME = "primary_scanner"

    def __init__(
        self,
        *,
        db: Database,
        config: Config,
        provider: MarketDataProvider,
        risk: RiskEngine,
        paper: PaperEngine,
    ):
        self.db = db
        self.config = config
        self.provider = provider
        self.risk = risk
        self.paper = paper
        self._owner = f"{id(self)}:{uuid.uuid4().hex}"

    def _lease_ttl_seconds(self) -> int:
        timeout = self.config.dexscreener.timeout_seconds if self.provider.synthetic is False else 0
        return max(120, int(timeout * 8), int(self.config.app.scan_interval_seconds * 2))

    def acquire_lease(self, now: datetime, owner_id: str | None = None) -> tuple[bool, str]:
        now = ensure_utc(now)
        owner = owner_id or self._owner
        expires = now + timedelta(seconds=self._lease_ttl_seconds())
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM scan_leases WHERE name = ? AND expires_at <= ?",
                (self.LEASE_NAME, to_iso(now)),
            )
            existing = conn.execute(
                "SELECT owner_id FROM scan_leases WHERE name = ?", (self.LEASE_NAME,)
            ).fetchone()
            if existing:
                return False, self._owner
            conn.execute(
                "INSERT INTO scan_leases(name, owner_id, acquired_at, expires_at) VALUES (?, ?, ?, ?)",
                (self.LEASE_NAME, owner, to_iso(now), to_iso(expires)),
            )
            return True, owner

    def release_lease(self, now: datetime, owner_id: str | None = None) -> None:
        owner = owner_id or self._owner
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM scan_leases WHERE name = ? AND owner_id = ?",
                (self.LEASE_NAME, owner),
            )

    def _reserve_requests(self, now: datetime) -> int:
        if self.provider.synthetic:
            reserve = 1
            limit = int(self.config.app.max_requests_per_minute)
        else:
            reserve = max(1, min(3, len(self.config.dexscreener.search_queries)))
            limit = min(
                int(self.config.app.max_requests_per_minute),
                int(self.config.dexscreener.max_requests_per_minute),
            )
        window_start = now - timedelta(seconds=60)
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM provider_requests WHERE requested_at < ?",
                (to_iso(now - timedelta(minutes=10)),),
            )
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM provider_requests WHERE provider = ? AND requested_at > ?",
                (self.provider.name, to_iso(window_start)),
            ).fetchone()
            used = int(row["c"]) if row else 0
            if used + reserve > limit:
                raise RateLimitExceeded(
                    f"Provider rate limit reached: used={used}, reserve={reserve}, limit={limit}/minute"
                )
            for _ in range(reserve):
                conn.execute(
                    "INSERT INTO provider_requests(provider, requested_at) VALUES (?, ?)",
                    (self.provider.name, to_iso(now)),
                )
        return reserve

    @staticmethod
    def _sanitize_errors(errors: list[str]) -> list[str]:
        safe: list[str] = []
        for error in errors[:20]:
            text = " ".join(str(error).split())[:300]
            if text:
                safe.append(text)
        return safe

    def _mark_orphans(self, now: datetime) -> None:
        cutoff = now - timedelta(minutes=15)
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                UPDATE scans
                SET status = 'FAILED', finished_at = ?, error = 'ORPHANED_RUNNING_SCAN'
                WHERE status = 'RUNNING' AND started_at < ?
                  AND id != COALESCE((SELECT MAX(id) FROM scans), -1)
                """,
                (to_iso(now), to_iso(cutoff)),
            )

    def _create_scan(self, now: datetime, trigger: str) -> int:
        with self.db.transaction(immediate=True) as conn:
            cursor = conn.execute(
                """
                INSERT INTO scans(started_at, trigger_type, provider, mode, status, synthetic,
                                  tokens_seen, passed, held, rejected, meta_json)
                VALUES (?, ?, ?, ?, 'RUNNING', ?, 0, 0, 0, 0, '{}')
                """,
                (
                    to_iso(now), trigger, self.provider.name,
                    "DEMO_SYNTHETIC" if self.provider.synthetic else "FORWARD_PAPER",
                    1 if self.provider.synthetic else 0,
                ),
            )
            return int(cursor.lastrowid)

    def _finish_scan(
        self,
        scan_id: int,
        now: datetime,
        *,
        status: str,
        counts: Counter[str],
        errors: list[str],
        paper_results: list[dict[str, Any]],
        meta: dict[str, Any] | None = None,
    ) -> None:
        meta_payload = dict(meta or {})
        meta_payload["provider_errors"] = errors
        meta_payload["paper_results"] = paper_results
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                UPDATE scans SET finished_at = ?, status = ?, tokens_seen = ?, passed = ?, held = ?,
                    rejected = ?, error = ?, meta_json = ?
                WHERE id = ?
                """,
                (
                    to_iso(now), status, sum(counts.values()), counts["PAPER_BUY_CANDIDATE"],
                    counts["HOLD_INSUFFICIENT_DATA"], counts["REJECT"],
                    " | ".join(errors)[:2000] if errors else None,
                    json_dumps(meta_payload), scan_id,
                ),
            )

    async def run_scan(self, *, trigger: str = "manual", now: datetime | None = None) -> ScanOutcome:
        now = ensure_utc(now or datetime.now(timezone.utc))
        acquired, owner = self.acquire_lease(now)
        if not acquired:
            return ScanOutcome(
                scan_id=None, status="BUSY", trigger=trigger, provider=self.provider.name,
                synthetic=self.provider.synthetic,
                errors=["SCAN_ALREADY_RUNNING"],
                started_at=to_iso(now), finished_at=to_iso(now),
            )

        scan_id: int | None = None
        counts: Counter[str] = Counter()
        errors: list[str] = []
        paper_results: list[dict[str, Any]] = []
        stored_snapshots: dict[str, tuple[int, TokenSnapshot]] = {}
        decisions_by_pair: dict[str, RiskDecision] = {}
        assessment_ids: dict[int, int] = {}
        status = "FAILED"
        meta: dict[str, Any] = {}

        try:
            self._mark_orphans(now)
            scan_id = self._create_scan(now, trigger)
            self._reserve_requests(now)
            timeout_seconds = max(10.0, float(self.config.dexscreener.timeout_seconds) * 4)
            try:
                batch: ProviderBatch = await asyncio.wait_for(
                    self.provider.fetch(
                        "solana",
                        self.config.app.max_tokens_per_scan,
                        now,
                    ),
                    timeout=timeout_seconds,
                )
            except TimeoutError:
                errors.append("PROVIDER_TIMEOUT")
                batch = None
            except ProviderError as exc:
                errors.append(str(exc))
                batch = None
            except Exception as exc:  # defensive: malformed/unexpected provider failures do not crash the app
                logger.warning("Unexpected provider failure type=%s", type(exc).__name__)
                errors.append(f"PROVIDER_ERROR_{type(exc).__name__}")
                batch = None

            if batch is not None:
                errors.extend(self._sanitize_errors(batch.errors))
                if batch.source:
                    meta["provider_source"] = batch.source
                if batch.synthetic != self.provider.synthetic:
                    errors.append("PROVIDER_SYNTHETIC_FLAG_MISMATCH")

                seen: set[str] = set()
                for candidate in batch.snapshots:
                    if len(stored_snapshots) >= self.config.app.max_tokens_per_scan:
                        errors.append("TOKEN_LIMIT_TRUNCATED")
                        break
                    try:
                        snapshot = TokenSnapshot.model_validate(candidate.model_dump())
                    except Exception:
                        errors.append("MALFORMED_SNAPSHOT_SKIPPED")
                        continue
                    if snapshot.chain != "solana" and self.provider.synthetic:
                        errors.append("UNSUPPORTED_SNAPSHOT_CHAIN")
                        continue
                    if snapshot.synthetic != self.provider.synthetic:
                        errors.append("SNAPSHOT_SYNTHETIC_FLAG_MISMATCH_SKIPPED")
                        continue
                    if snapshot.fetched_at > now + timedelta(seconds=60):
                        errors.append("SNAPSHOT_TIMESTAMP_IN_FUTURE_SKIPPED")
                        continue
                    if snapshot.pair_key in seen:
                        errors.append("DUPLICATE_PAIR_SKIPPED")
                        continue
                    seen.add(snapshot.pair_key)

                    payload = snapshot.serializable()
                    try:
                        with self.db.transaction(immediate=True) as conn:
                            cursor = conn.execute(
                                """
                                INSERT INTO snapshots(
                                    scan_id, chain, token_address, pair_address, symbol, name, source,
                                    synthetic, observed_at, fetched_at, payload_json
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    scan_id, snapshot.chain, snapshot.token_address, snapshot.pair_address,
                                    snapshot.symbol, snapshot.name, snapshot.source,
                                    1 if snapshot.synthetic else 0, to_iso(snapshot.observed_at),
                                    to_iso(snapshot.fetched_at), json_dumps(payload),
                                ),
                            )
                            snapshot_id = int(cursor.lastrowid)
                    except Exception:
                        errors.append("DUPLICATE_OR_INVALID_SNAPSHOT_SKIPPED")
                        continue

                    decision = self.risk.assess(snapshot, now, snapshot_id=snapshot_id)
                    with self.db.transaction(immediate=True) as conn:
                        assessment_cursor = conn.execute(
                            """
                            INSERT INTO assessments(
                                snapshot_id, scan_id, chain, token_address, pair_address, symbol,
                                assessed_at, score, label, synthetic, rule_version, data_age_seconds,
                                reasons_json, breakdown_json, missing_critical_json
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                snapshot_id, scan_id, snapshot.chain, snapshot.token_address,
                                snapshot.pair_address, snapshot.symbol, to_iso(decision.assessed_at),
                                decision.score, decision.label, 1 if decision.synthetic else 0,
                                decision.rules_version, decision.data_age_seconds,
                                json_dumps(decision.reasons),
                                json_dumps([item.serializable() for item in decision.breakdown]),
                                json_dumps(decision.missing_critical),
                            ),
                        )
                        assessment_id = int(assessment_cursor.lastrowid)
                    counts[decision.label] += 1
                    stored_snapshots[snapshot.pair_key] = (snapshot_id, snapshot)
                    decisions_by_pair[snapshot.pair_key] = decision
                    assessment_ids[snapshot_id] = assessment_id

                status = "COMPLETED_WITH_ERRORS" if errors else "COMPLETED"
                if not batch.snapshots and not errors:
                    errors.append("NO_PAIRS_RETURNED")
                    status = "COMPLETED_WITH_ERRORS"

            # Paper strategy hooks run even on provider failure so a blocked exit is journaled.
            opened = self.paper.get_open_position()
            if opened:
                position = opened["position"]
                pair_key = f"{position['chain']}:{position['pair_address']}"
                stored = stored_snapshots.get(pair_key)
                snapshot = stored[1] if stored else None
                snapshot_id = stored[0] if stored else None
                decision = decisions_by_pair.get(pair_key)
                assessment_id = assessment_ids.get(snapshot_id) if snapshot_id is not None else None
                # Equity mark is taken BEFORE any exit decision, so the drawdown series
                # reflects the mark the decision was made on.
                view = self.paper.open_position_view(now, latest_price=None)
                if snapshot is not None and view is not None:
                    quote, liquidity, issue = self.paper.fresh_quote(
                        snapshot, now,
                        expected_chain=position["chain"],
                        expected_token_address=position["token_address"],
                        expected_pair_address=position["pair_address"],
                    )
                    if not issue and quote is not None and liquidity is not None:
                        view = self.paper.open_position_view(
                            now,
                            latest_price=float(quote),
                            latest_liquidity=float(liquidity),
                            quote_observed_at=to_iso(snapshot.fields["price_usd"].observed_at),
                        )
                equity = self.paper.mark_equity(now, view)
                if equity.get("available"):
                    last_mark = self.db.fetchone(
                        "SELECT mark_key, equity_usd FROM equity_marks ORDER BY id DESC LIMIT 1"
                    )
                    mark_key = view.get("mark_observed_at") or "FLAT"
                    duplicate = (
                        last_mark is not None
                        and last_mark["mark_key"] == mark_key
                        and abs(float(last_mark["equity_usd"]) - float(equity["equity_usd"])) < 1e-9
                    )
                    if not duplicate:
                        with self.db.transaction(immediate=True) as conn:
                            conn.execute(
                                """
                                INSERT INTO equity_marks(
                                    marked_at, mark_key, cash_balance_usd, net_liquidation_value_usd,
                                    estimated_exit_costs_usd, equity_usd, synthetic
                                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    to_iso(now), str(mark_key), float(equity["cash_balance_usd"]),
                                    float(equity["net_liquidation_value_usd"]),
                                    float(equity["estimated_exit_costs_usd"]),
                                    float(equity["equity_usd"]),
                                    1 if self.provider.synthetic else 0,
                                ),
                            )
                result = self.paper.evaluate_open_position(
                    now=now, snapshot=snapshot, decision=decision,
                    assessment_id=assessment_id, snapshot_id=snapshot_id,
                )
                if result is not None:
                    paper_results.append(result.serializable())

            entry_results = self.paper.maybe_enter_forward(
                now=now,
                decisions=list(decisions_by_pair.values()),
                snapshots=[(snapshot_id, snapshot) for snapshot_id, snapshot in stored_snapshots.values()],
                assessment_ids=assessment_ids,
            )
            paper_results.extend(result.serializable() for result in entry_results)

        except RateLimitExceeded as exc:
            errors.append(str(exc))
            status = "FAILED"
            logger.warning("Scan rate limited")
        except Exception as exc:
            logger.exception("Unexpected scan failure type=%s", type(exc).__name__)
            errors.append(f"SCAN_ERROR_{type(exc).__name__}")
            status = "FAILED"
        finally:
            try:
                if scan_id is not None:
                    self._finish_scan(
                        scan_id, now, status=status, counts=counts, errors=errors,
                        paper_results=paper_results, meta=meta,
                    )
            finally:
                self.release_lease(now, owner)

        return ScanOutcome(
            scan_id=scan_id,
            status=status,
            trigger=trigger,
            provider=self.provider.name,
            synthetic=self.provider.synthetic,
            tokens_seen=sum(counts.values()),
            passed=counts["PAPER_BUY_CANDIDATE"],
            held=counts["HOLD_INSUFFICIENT_DATA"],
            rejected=counts["REJECT"],
            errors=errors,
            paper_results=paper_results,
            started_at=to_iso(now),
            finished_at=to_iso(now),
        )
