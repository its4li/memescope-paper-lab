from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from memescope.config import Config
from memescope.db import Database, json_dumps, json_loads
from memescope.models import RiskDecision, TokenSnapshot, ensure_utc, parse_iso, to_iso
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
    coverage: dict[str, Any] = field(default_factory=dict)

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
            "coverage": self.coverage,
            "returned": self.coverage.get("returned", 0),
            "evaluated": self.coverage.get("evaluated", 0),
            "queued": self.coverage.get("queued", 0),
            "deferred": self.coverage.get("deferred", 0),
            "excluded": self.coverage.get("excluded", 0),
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
        timeout = getattr(self.provider, "timeout_seconds", None)
        if timeout is None:
            timeout = self.config.dexscreener.timeout_seconds if self.provider.synthetic is False else 0
        return max(
            120,
            int(float(timeout) * 8),
            int(self.config.effective_scan_interval_seconds() * 2),
        )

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
            planned = getattr(self.provider, "planned_requests", None)
            if planned is None:
                planned = max(1, min(3, len(self.config.dexscreener.search_queries)))
            reserve = max(1, int(planned))
            provider_limit = getattr(self.provider, "max_requests_per_minute", None)
            if provider_limit is None:
                provider_limit = self.config.dexscreener.max_requests_per_minute
            limit = min(int(self.config.app.max_requests_per_minute), int(provider_limit))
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

    def _persist_raw_responses(
        self, batch: ProviderBatch, scan_id: int, now: datetime
    ) -> tuple[dict[str, int], int, list[str]]:
        ref_to_id: dict[str, int] = {}
        errors: list[str] = []
        stored = 0
        for index, record in enumerate(batch.raw_responses or []):
            if not isinstance(record, dict):
                errors.append("RAW_RESPONSE_MALFORMED_SKIPPED")
                continue
            raw_ref = record.get("raw_ref")
            body_text = record.get("body_text")
            raw_hash = record.get("sha256")
            if not isinstance(raw_ref, str) or not raw_ref or not isinstance(body_text, str) or not isinstance(raw_hash, str):
                errors.append("RAW_RESPONSE_INCOMPLETE_SKIPPED")
                continue
            if hashlib.sha256(body_text.encode("utf-8")).hexdigest() != raw_hash:
                errors.append(f"RAW_RESPONSE_HASH_MISMATCH:{index}")
            status_code = record.get("status_code")
            if status_code is not None:
                try:
                    status_code = int(status_code)
                except (TypeError, ValueError):
                    status_code = None
            fetched_raw = record.get("fetched_at")
            try:
                fetched_at = ensure_utc(parse_iso(str(fetched_raw))) if fetched_raw else now
            except ValueError:
                fetched_at = now
            params = record.get("params")
            if not isinstance(params, dict):
                params = {}
            try:
                with self.db.transaction(immediate=True) as conn:
                    cursor = conn.execute(
                        """
                        INSERT INTO provider_raw_responses(
                            scan_id, provider, kind, endpoint, params_json, query, source_url,
                            fetched_at, status_code, sha256, body_text, content_type, synthetic, error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            scan_id, self.provider.name, str(record.get("kind") or "unknown"),
                            str(record.get("endpoint") or ""), json_dumps(params),
                            str(record.get("query") or ""), str(record.get("source_url") or ""),
                            to_iso(fetched_at), status_code, raw_hash, body_text,
                            str(record.get("content_type") or ""),
                            1 if bool(record.get("synthetic", self.provider.synthetic)) else 0,
                            record.get("error") if isinstance(record.get("error"), str) else None,
                        ),
                    )
                    raw_id = int(cursor.lastrowid)
            except Exception:
                errors.append("RAW_RESPONSE_PERSIST_FAILED")
                continue
            ref_to_id[raw_ref] = raw_id
            stored += 1
        return ref_to_id, stored, errors

    def _persist_ohlcv(
        self,
        batch: ProviderBatch,
        scan_id: int,
        raw_ref_to_id: dict[str, int],
        now: datetime,
    ) -> tuple[int, list[str]]:
        inserted = 0
        errors: list[str] = []
        for series in batch.ohlcv_series or []:
            if not isinstance(series, dict):
                errors.append("OHLCV_SERIES_MALFORMED_SKIPPED")
                continue
            raw_ref = series.get("raw_ref")
            raw_id = raw_ref_to_id.get(raw_ref) if isinstance(raw_ref, str) else None
            if raw_id is None:
                errors.append("OHLCV_RAW_RESPONSE_UNLINKED_SKIPPED")
                continue
            series_synthetic = bool(series.get("synthetic", self.provider.synthetic))
            if series_synthetic != bool(self.provider.synthetic):
                errors.append("OHLCV_SYNTHETIC_FLAG_MISMATCH_SKIPPED")
                continue
            try:
                chain = str(series["chain"])
                pool = str(series["pool_address"])
                token = str(series["token_address"])
                timeframe = str(series["timeframe"])
                aggregate = int(series["aggregate"])
                interval_seconds = int(series["interval_seconds"])
                currency = str(series["currency"])
                token_side = str(series["token_side"])
                observed_at = ensure_utc(parse_iso(str(series["observed_at"])))
                provider = str(series.get("provider") or self.provider.name)
                if chain != "solana" or not pool or not token or aggregate <= 0 or interval_seconds <= 0:
                    raise ValueError("invalid series identity")
                if observed_at > now + timedelta(seconds=60):
                    errors.append("OHLCV_FUTURE_OBSERVATION_SKIPPED")
                    continue
            except (KeyError, TypeError, ValueError):
                errors.append("OHLCV_SERIES_INVALID_SKIPPED")
                continue
            for candle in series.get("candles") or []:
                try:
                    candle_at = ensure_utc(parse_iso(str(candle["candle_at"])))
                    open_p = float(candle["open"])
                    high_p = float(candle["high"])
                    low_p = float(candle["low"])
                    close_p = float(candle["close"])
                    volume = float(candle["volume"])
                    values = (open_p, high_p, low_p, close_p, volume)
                    if not all(math.isfinite(v) for v in values):
                        raise ValueError("non-finite")
                    if min(open_p, high_p, low_p, close_p) <= 0 or volume < 0:
                        raise ValueError("non-positive price or negative volume")
                    if high_p < max(open_p, close_p) or low_p > min(open_p, close_p) or low_p > high_p:
                        raise ValueError("invalid OHLC range")
                    if candle_at > observed_at:
                        errors.append("OHLCV_FUTURE_CANDLE_SKIPPED")
                        continue
                except (KeyError, TypeError, ValueError):
                    errors.append("OHLCV_CANDLE_INVALID_SKIPPED")
                    continue
                try:
                    with self.db.transaction(immediate=True) as conn:
                        cursor = conn.execute(
                            """
                            INSERT OR IGNORE INTO ohlcv_candles(
                                scan_id, raw_response_id, provider, chain, pool_address, token_address,
                                timeframe, aggregate, candle_at, interval_seconds,
                                open, high, low, close, volume, currency, token_side,
                                observed_at, synthetic
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                scan_id, raw_id, provider, chain, pool, token, timeframe, aggregate,
                                to_iso(candle_at), interval_seconds, open_p, high_p, low_p, close_p,
                                volume, currency, token_side, to_iso(observed_at),
                                1 if series_synthetic else 0,
                            ),
                        )
                        inserted += int(cursor.rowcount or 0)
                except Exception:
                    errors.append("OHLCV_PERSIST_FAILED")
        return inserted, errors

    @staticmethod
    def _record_pool_discovery(
        conn: Any, snapshot: TokenSnapshot, scan_id: int, now: datetime
    ) -> None:
        raw = snapshot.raw if isinstance(snapshot.raw, dict) else {}
        quote_token = raw.get("quote_token")
        quote_address = (
            quote_token.get("address") if isinstance(quote_token, dict) and isinstance(quote_token.get("address"), str)
            else None
        )
        source_created = raw.get("source_created_at")
        source_created = source_created if isinstance(source_created, str) else None
        provenance = {
            "provider": snapshot.source,
            "observed_at": to_iso(snapshot.observed_at),
            "fetched_at": to_iso(snapshot.fetched_at),
            "endpoint": raw.get("endpoint"),
            "query": raw.get("query"),
            "raw_hash": raw.get("raw_hash"),
            "first_seen_policy": "first local scan observation time (UTC); never overwritten",
        }
        conn.execute(
            """
            INSERT INTO pool_discovery(
                chain, pool_address, token_address, quote_token_address, symbol, name,
                first_provider, last_provider, first_seen_at, last_seen_at, first_scan_id,
                last_scan_id, source_created_at, synthetic, provenance_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chain, pool_address) DO UPDATE SET
                last_provider = excluded.last_provider,
                last_seen_at = excluded.last_seen_at,
                last_scan_id = excluded.last_scan_id,
                source_created_at = COALESCE(pool_discovery.source_created_at, excluded.source_created_at),
                provenance_json = excluded.provenance_json
            """,
            (
                snapshot.chain, snapshot.pair_address, snapshot.token_address, quote_address,
                snapshot.symbol, snapshot.name, snapshot.source, snapshot.source,
                to_iso(now), to_iso(now), scan_id, scan_id, source_created,
                1 if snapshot.synthetic else 0, json_dumps(provenance),
            ),
        )

    @staticmethod
    def _empty_coverage() -> dict[str, Any]:
        return {
            "returned": 0,
            "evaluated": 0,
            "queued": 0,
            "deferred": 0,
            "excluded": 0,
            "returned_pool_ids": [],
            "evaluated_pool_ids": [],
            "queued_pool_ids": [],
            "deferred_pool_ids": [],
            "excluded_pool_ids": [],
            "deferred_pools": [],
            "excluded_pools": [],
            "page_overflow": 0,
            "queue_depth": 0,
            "partial_reasons": [],
            "warnings": [],
            "complete": False,
        }

    def _pending_queue_rows(self) -> list[Any]:
        return self.db.fetchall(
            """
            SELECT * FROM pool_evaluation_queue
            WHERE provider = ? AND synthetic = ? AND status = 'PENDING'
            ORDER BY evaluation_count ASC, queued_at ASC, id ASC
            """,
            (self.provider.name, 1 if self.provider.synthetic else 0),
        )

    def _queue_upsert(
        self,
        conn: Any,
        snapshot: TokenSnapshot,
        scan_id: int,
        now: datetime,
        first_seen_at: str,
    ) -> None:
        raw = snapshot.raw if isinstance(snapshot.raw, dict) else {}
        source_created = raw.get("source_created_at")
        source_created = source_created if isinstance(source_created, str) else None
        snapshot_json = json_dumps(snapshot.serializable())
        synthetic_flag = 1 if snapshot.synthetic else 0
        existing = conn.execute(
            """
            SELECT id, status, first_seen_at FROM pool_evaluation_queue
            WHERE provider = ? AND chain = ? AND pool_address = ?
            """,
            (self.provider.name, snapshot.chain, snapshot.pair_address),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO pool_evaluation_queue(
                    provider, chain, pool_address, token_address, snapshot_json,
                    observed_at, fetched_at, first_seen_at, source_created_at,
                    queued_at, queued_scan_id, last_reason, synthetic, status,
                    evaluation_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'AWAITING_EVALUATION', ?, 'PENDING', 0)
                """,
                (
                    self.provider.name, snapshot.chain, snapshot.pair_address,
                    snapshot.token_address, snapshot_json, to_iso(snapshot.observed_at),
                    to_iso(snapshot.fetched_at), first_seen_at, source_created,
                    to_iso(now), scan_id, synthetic_flag,
                ),
            )
            return
        if str(existing["status"]) == "PENDING":
            # Canonical (provider, chain, pool) is already queued; keep the first queued
            # observation and immutable first_seen_at instead of duplicating it.
            return
        conn.execute(
            """
            UPDATE pool_evaluation_queue
            SET token_address = ?, snapshot_json = ?, observed_at = ?, fetched_at = ?,
                first_seen_at = ?, source_created_at = ?, queued_at = ?, queued_scan_id = ?,
                last_reason = 'REQUEUED_AFTER_EVALUATION', status = 'PENDING'
            WHERE id = ?
            """,
            (
                snapshot.token_address, snapshot_json, to_iso(snapshot.observed_at),
                to_iso(snapshot.fetched_at), str(existing["first_seen_at"] or first_seen_at),
                source_created, to_iso(now), scan_id, int(existing["id"]),
            ),
        )

    def _select_queue_rows(self, max_items: int, open_pool_key: str | None) -> list[Any]:
        rows = self._pending_queue_rows()
        if not rows:
            return []
        min_count = min(int(row["evaluation_count"]) for row in rows)
        selected: list[Any] = []
        selected_ids: set[int] = set()
        if open_pool_key:
            for row in rows:
                if f"{row['chain']}:{row['pool_address']}" == open_pool_key:
                    selected.append(row)
                    selected_ids.add(int(row["id"]))
                    break
        for row in rows:
            if len(selected) >= max_items:
                break
            if int(row["id"]) in selected_ids:
                continue
            if int(row["evaluation_count"]) != min_count:
                continue
            selected.append(row)
            selected_ids.add(int(row["id"]))
        return selected

    async def run_scan(self, *, trigger: str = "manual", now: datetime | None = None) -> ScanOutcome:
        now = ensure_utc(now or datetime.now(timezone.utc))
        acquired, owner = self.acquire_lease(now)
        if not acquired:
            coverage = self._empty_coverage()
            return ScanOutcome(
                scan_id=None, status="BUSY", trigger=trigger, provider=self.provider.name,
                synthetic=self.provider.synthetic,
                errors=["SCAN_ALREADY_RUNNING"],
                started_at=to_iso(now), finished_at=to_iso(now),
                coverage=coverage,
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
        raw_ref_to_id: dict[str, int] = {}
        raw_stored = 0
        ohlcv_stored = 0
        coverage = self._empty_coverage()

        try:
            self._mark_orphans(now)
            scan_id = self._create_scan(now, trigger)
            self._reserve_requests(now)
            provider_timeout = getattr(self.provider, "timeout_seconds", None)
            if provider_timeout is None:
                provider_timeout = self.config.dexscreener.timeout_seconds
            planned = int(getattr(self.provider, "planned_requests", 1) or 1)
            timeout_seconds = max(15.0, float(provider_timeout) * (planned + 1) + 5.0)
            fetch_limit = int(self.config.app.max_tokens_per_scan)
            discovery_limit = getattr(self.provider, "discovery_limit", None)
            if discovery_limit is not None:
                fetch_limit = max(fetch_limit, int(discovery_limit))
            try:
                batch: ProviderBatch = await asyncio.wait_for(
                    self.provider.fetch("solana", fetch_limit, now),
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
                raw_batch_errors = list(batch.errors)
                truncation_warning = "NEW_POOLS_TRUNCATED_BY_PAGE_OR_TOKEN_LIMIT" in raw_batch_errors
                if truncation_warning:
                    raw_batch_errors = [
                        item for item in raw_batch_errors
                        if item != "NEW_POOLS_TRUNCATED_BY_PAGE_OR_TOKEN_LIMIT"
                    ]
                    coverage["warnings"].append("NEW_POOLS_TRUNCATED_BY_PAGE_OR_TOKEN_LIMIT")
                errors.extend(self._sanitize_errors(raw_batch_errors))
                if batch.source:
                    meta["provider_source"] = batch.source
                if batch.synthetic != self.provider.synthetic:
                    errors.append("PROVIDER_SYNTHETIC_FLAG_MISMATCH")

                raw_ref_to_id, raw_stored, raw_errors = self._persist_raw_responses(batch, scan_id, now)
                errors.extend(raw_errors)
                meta["raw_responses_stored"] = raw_stored

                batch_coverage = batch.coverage if isinstance(batch.coverage, dict) else {}
                provider_excluded: list[dict[str, str]] = []
                raw_excluded = batch_coverage.get("excluded_pools")
                if isinstance(raw_excluded, list):
                    for item in raw_excluded:
                        if isinstance(item, dict):
                            pool_id = item.get("pool_id")
                            reason = item.get("reason")
                            if isinstance(pool_id, str) and isinstance(reason, str):
                                provider_excluded.append({"pool_id": pool_id, "reason": reason})
                        elif isinstance(item, str):
                            provider_excluded.append(
                                {"pool_id": item, "reason": "PROVIDER_EXCLUDED_POOL"}
                            )
                reported_count: int | None = None
                if isinstance(batch_coverage.get("reported_pool_count"), int):
                    reported_count = max(0, int(batch_coverage["reported_pool_count"]))
                reported_ids: list[str] = []
                if isinstance(batch_coverage.get("reported_pool_ids"), list):
                    reported_ids = [
                        str(item) for item in batch_coverage["reported_pool_ids"]
                        if isinstance(item, str)
                    ]
                overflow_count = 0
                if isinstance(batch_coverage.get("overflow_count"), int):
                    overflow_count = max(0, int(batch_coverage["overflow_count"]))
                if overflow_count == 0 and truncation_warning:
                    overflow_count = sum(
                        1 for item in provider_excluded
                        if "PROVIDER_PAGE_OVERFLOW" in item["reason"]
                    )

                returned_count = (
                    reported_count
                    if reported_count is not None
                    else max(len(batch.snapshots) + len(provider_excluded), len(reported_ids))
                )
                if reported_ids:
                    returned_ids = list(reported_ids)
                else:
                    returned_ids = []
                    for candidate in batch.snapshots:
                        try:
                            returned_ids.append(candidate.pair_key)
                        except Exception:
                            returned_ids.append(
                                f"{getattr(candidate, 'chain', 'solana')}:"
                                f"{getattr(candidate, 'pair_address', '')}"
                            )
                coverage["returned"] = returned_count
                coverage["returned_pool_ids"] = returned_ids
                coverage["excluded_pools"].extend(provider_excluded)
                coverage["page_overflow"] = overflow_count

                current_snapshots: list[TokenSnapshot] = []
                seen: set[str] = set()
                for index, candidate in enumerate(batch.snapshots):
                    try:
                        snapshot = TokenSnapshot.model_validate(candidate.model_dump())
                    except Exception:
                        errors.append("MALFORMED_SNAPSHOT_SKIPPED")
                        coverage["excluded_pools"].append(
                            {
                                "pool_id": (
                                    f"provider_snapshot_index:{index}"
                                ),
                                "reason": "MALFORMED_SNAPSHOT_SKIPPED",
                            }
                        )
                        continue
                    if snapshot.chain != "solana" and self.provider.synthetic:
                        errors.append("UNSUPPORTED_SNAPSHOT_CHAIN")
                        coverage["excluded_pools"].append(
                            {"pool_id": snapshot.pair_key, "reason": "UNSUPPORTED_SNAPSHOT_CHAIN"}
                        )
                        continue
                    if snapshot.synthetic != self.provider.synthetic:
                        errors.append("SNAPSHOT_SYNTHETIC_FLAG_MISMATCH_SKIPPED")
                        coverage["excluded_pools"].append(
                            {
                                "pool_id": snapshot.pair_key,
                                "reason": "SNAPSHOT_SYNTHETIC_FLAG_MISMATCH_SKIPPED",
                            }
                        )
                        continue
                    if snapshot.fetched_at > now + timedelta(seconds=60):
                        errors.append("SNAPSHOT_TIMESTAMP_IN_FUTURE_SKIPPED")
                        coverage["excluded_pools"].append(
                            {
                                "pool_id": snapshot.pair_key,
                                "reason": "SNAPSHOT_TIMESTAMP_IN_FUTURE_SKIPPED",
                            }
                        )
                        continue
                    if snapshot.pair_key in seen:
                        errors.append("DUPLICATE_PAIR_SKIPPED")
                        coverage["excluded_pools"].append(
                            {"pool_id": snapshot.pair_key, "reason": "DUPLICATE_PAIR_SKIPPED"}
                        )
                        continue
                    seen.add(snapshot.pair_key)
                    current_snapshots.append(snapshot)

                for snapshot in current_snapshots:
                    try:
                        with self.db.transaction(immediate=True) as conn:
                            self._record_pool_discovery(conn, snapshot, scan_id, now)
                            discovery_row = conn.execute(
                                "SELECT first_seen_at FROM pool_discovery WHERE chain = ? AND pool_address = ?",
                                (snapshot.chain, snapshot.pair_address),
                            ).fetchone()
                            first_seen_at = (
                                str(discovery_row["first_seen_at"])
                                if discovery_row is not None
                                else to_iso(now)
                            )
                            self._queue_upsert(conn, snapshot, scan_id, now, first_seen_at)
                    except Exception:
                        errors.append("QUEUE_OR_DISCOVERY_PERSIST_FAILED")
                        coverage["excluded_pools"].append(
                            {"pool_id": snapshot.pair_key, "reason": "QUEUE_OR_DISCOVERY_PERSIST_FAILED"}
                        )

                opened_before = self.paper.get_open_position()
                open_pool_key = (
                    f"{opened_before['position']['chain']}:{opened_before['position']['pair_address']}"
                    if opened_before is not None
                    else None
                )
                selected_rows = self._select_queue_rows(
                    int(self.config.app.max_tokens_per_scan), open_pool_key
                )
                evaluated_pool_ids: list[str] = []
                for row in selected_rows:
                    pool_key = f"{row['chain']}:{row['pool_address']}"
                    try:
                        snapshot = TokenSnapshot.model_validate(
                            json_loads(row["snapshot_json"], {})
                        )
                    except Exception:
                        errors.append("QUEUED_SNAPSHOT_INVALID_SKIPPED")
                        coverage["excluded_pools"].append(
                            {"pool_id": pool_key, "reason": "QUEUED_SNAPSHOT_INVALID_SKIPPED"}
                        )
                        with self.db.transaction(immediate=True) as conn:
                            conn.execute(
                                """
                                UPDATE pool_evaluation_queue
                                SET status = 'EXCLUDED', evaluated_scan_id = ?, evaluated_at = ?,
                                    last_reason = 'QUEUED_SNAPSHOT_INVALID'
                                WHERE id = ? AND status = 'PENDING'
                                """,
                                (scan_id, to_iso(now), int(row["id"])),
                            )
                        continue
                    if snapshot.synthetic != self.provider.synthetic:
                        errors.append("QUEUED_SNAPSHOT_SYNTHETIC_FLAG_MISMATCH_SKIPPED")
                        coverage["excluded_pools"].append(
                            {
                                "pool_id": pool_key,
                                "reason": "QUEUED_SNAPSHOT_SYNTHETIC_FLAG_MISMATCH_SKIPPED",
                            }
                        )
                        with self.db.transaction(immediate=True) as conn:
                            conn.execute(
                                """
                                UPDATE pool_evaluation_queue
                                SET status = 'EXCLUDED', evaluated_scan_id = ?, evaluated_at = ?,
                                    last_reason = 'QUEUED_SNAPSHOT_SYNTHETIC_FLAG_MISMATCH'
                                WHERE id = ? AND status = 'PENDING'
                                """,
                                (scan_id, to_iso(now), int(row["id"])),
                            )
                        continue
                    try:
                        with self.db.transaction(immediate=True) as conn:
                            snapshot_cursor = conn.execute(
                                """
                                INSERT INTO snapshots(
                                    scan_id, chain, token_address, pair_address, symbol, name, source,
                                    synthetic, observed_at, fetched_at, payload_json
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    scan_id, snapshot.chain, snapshot.token_address,
                                    snapshot.pair_address, snapshot.symbol, snapshot.name,
                                    snapshot.source, 1 if snapshot.synthetic else 0,
                                    to_iso(snapshot.observed_at), to_iso(snapshot.fetched_at),
                                    json_dumps(snapshot.serializable()),
                                ),
                            )
                            snapshot_id = int(snapshot_cursor.lastrowid)
                            queue_cursor = conn.execute(
                                """
                                UPDATE pool_evaluation_queue
                                SET status = 'EVALUATED', evaluated_scan_id = ?, evaluated_at = ?,
                                    evaluation_count = evaluation_count + 1, last_reason = 'EVALUATED'
                                WHERE id = ? AND status = 'PENDING'
                                """,
                                (scan_id, to_iso(now), int(row["id"])),
                            )
                            if int(queue_cursor.rowcount or 0) != 1:
                                raise RuntimeError("queue state changed")
                    except Exception:
                        errors.append("QUEUED_SNAPSHOT_PERSIST_FAILED")
                        coverage["excluded_pools"].append(
                            {"pool_id": pool_key, "reason": "QUEUED_SNAPSHOT_PERSIST_FAILED"}
                        )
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
                    evaluated_pool_ids.append(snapshot.pair_key)

                if batch.ohlcv_series:
                    ohlcv_stored, ohlcv_errors = self._persist_ohlcv(batch, scan_id, raw_ref_to_id, now)
                    errors.extend(ohlcv_errors)
                meta["ohlcv_candles_stored"] = ohlcv_stored

                pending_rows = self._pending_queue_rows()
                deferred_pools = [
                    {
                        "pool_id": f"{pending['chain']}:{pending['pool_address']}",
                        "reason": "EVALUATION_CAP_DEFERRED",
                        "first_seen_at": pending["first_seen_at"],
                        "queued_at": pending["queued_at"],
                        "evaluation_count": int(pending["evaluation_count"]),
                    }
                    for pending in pending_rows
                ]
                current_pool_ids = {snapshot.pair_key for snapshot in current_snapshots}
                evaluated_from_current = sum(
                    1 for pool_id in evaluated_pool_ids if pool_id in current_pool_ids
                )
                coverage.update(
                    {
                        "evaluated": len(evaluated_pool_ids),
                        "evaluated_pool_ids": evaluated_pool_ids,
                        "evaluated_from_current_returned": evaluated_from_current,
                        "evaluated_from_queue_backlog": len(evaluated_pool_ids) - evaluated_from_current,
                        "queued": len(pending_rows),
                        "queued_pool_ids": [item["pool_id"] for item in deferred_pools],
                        "deferred": len(pending_rows),
                        "deferred_pool_ids": [item["pool_id"] for item in deferred_pools],
                        "deferred_pools": deferred_pools,
                        "excluded": len(coverage["excluded_pools"]),
                        "excluded_pool_ids": [
                            item["pool_id"] for item in coverage["excluded_pools"]
                        ],
                        "queue_depth": len(pending_rows),
                    }
                )
                partial_reasons: list[str] = []
                if pending_rows:
                    partial_reasons.append("CANDIDATES_DEFERRED_TO_QUEUE")
                if overflow_count > 0:
                    partial_reasons.append("PROVIDER_PAGE_OVERFLOW_EXCLUDED")
                elif truncation_warning:
                    partial_reasons.append("PROVIDER_PAGE_TRUNCATION_WARNING")
                coverage["partial_reasons"] = partial_reasons
                partial = bool(
                    pending_rows
                    or overflow_count > 0
                    or truncation_warning
                    or (coverage["excluded"] > 0 and not errors)
                )
                if not batch.snapshots and not errors:
                    errors.append("NO_PAIRS_RETURNED")
                    partial = bool(pending_rows or overflow_count > 0 or truncation_warning)
                if partial and errors:
                    status = "COMPLETED_PARTIAL_WITH_ERRORS"
                elif partial:
                    status = "COMPLETED_PARTIAL"
                elif errors:
                    status = "COMPLETED_WITH_ERRORS"
                else:
                    status = "COMPLETED"
                coverage["complete"] = status == "COMPLETED"
                meta["coverage"] = coverage
                meta["queue_depth"] = len(pending_rows)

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
            meta["coverage"] = coverage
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
            coverage=coverage,
        )
