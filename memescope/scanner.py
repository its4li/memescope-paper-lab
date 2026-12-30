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
from memescope.models import FieldValue, RiskDecision, TokenSnapshot, ensure_utc, parse_iso, to_iso
from memescope.paper import PaperEngine
from memescope.providers.birdeye_holder import (
    BIRDEYE_HOLDER_COST_CU,
    BIRDEYE_HOLDER_LABEL,
    BIRDEYE_HOLDER_MAX_RPS,
    BirdeyeHolderReadOnlyProvider,
)
from memescope.providers.base import MarketDataProvider, ProviderBatch, ProviderError
from memescope.risk import RiskEngine
from memescope.solana_mint import (
    SolanaRpcGetAccountInfoSource,
    apply_mint_account_evidence,
    fetch_mint_account_info,
    parse_spl_mint_account,
)
from memescope.solana_holders import (
    HolderConcentrationFetch,
    SolanaRpcHolderConcentrationSource,
    apply_holder_concentration_evidence,
)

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
        mint_account_source: Any | None = None,
        mint_source: Any | None = None,
        smoke_mode: bool = False,
        quote_source: Any | None = None,
        holder_source: Any | None = None,
        solana_holder_source: Any | None = None,
    ):
        self.db = db
        self.config = config
        self.provider = provider
        self.risk = risk
        self.paper = paper
        if quote_source is not None:
            self.paper.set_quote_source(quote_source, require_live_quotes=True)
        self.smoke_mode = bool(smoke_mode)
        holder_config = config.birdeye_holder
        if not holder_config.enabled:
            self.holder_source = None
        elif holder_source is not None:
            self.holder_source = holder_source
        else:
            self.holder_source = BirdeyeHolderReadOnlyProvider(holder_config.api_key)
        chosen_source = mint_account_source if mint_account_source is not None else mint_source
        rpc_config = config.mint_authority_rpc
        rpc_explicitly_configured = bool(rpc_config.enabled and rpc_config.url)
        if not rpc_explicitly_configured:
            self.mint_account_source = None
        elif chosen_source is not None:
            self.mint_account_source = chosen_source
        else:
            self.mint_account_source = SolanaRpcGetAccountInfoSource(
                rpc_config.url,
                timeout_seconds=rpc_config.timeout_seconds,
            )
        holder_rpc_explicitly_configured = bool(
            rpc_config.enabled
            and rpc_config.url
            and rpc_config.holder_concentration_enabled
        )
        if not holder_rpc_explicitly_configured:
            self.solana_holder_source = None
        elif solana_holder_source is not None:
            self.solana_holder_source = solana_holder_source
        else:
            self.solana_holder_source = SolanaRpcHolderConcentrationSource(
                rpc_config.url,
                timeout_seconds=rpc_config.timeout_seconds,
            )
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

    def _request_limit(self) -> int:
        if self.provider.synthetic:
            return int(self.config.app.max_requests_per_minute)
        provider_limit = getattr(self.provider, "max_requests_per_minute", None)
        if provider_limit is None:
            provider_limit = self.config.dexscreener.max_requests_per_minute
        return min(int(self.config.app.max_requests_per_minute), int(provider_limit))

    def _reserve_requests(self, now: datetime) -> list[int]:
        if self.provider.synthetic:
            reserve = 1
        else:
            planned = getattr(self.provider, "planned_requests", None)
            if planned is None:
                planned = max(1, min(3, len(self.config.dexscreener.search_queries)))
            reserve = max(1, int(planned))
        limit = self._request_limit()
        window_start = now - timedelta(seconds=60)
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM provider_requests WHERE provider != ? AND requested_at < ?",
                (BIRDEYE_HOLDER_LABEL, to_iso(now - timedelta(minutes=10))),
            )
            conn.execute(
                "DELETE FROM provider_requests WHERE provider = ? AND requested_at < ?",
                (BIRDEYE_HOLDER_LABEL, to_iso(now - timedelta(days=45))),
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
            reservation_ids: list[int] = []
            for _ in range(reserve):
                cursor = conn.execute(
                    "INSERT INTO provider_requests(provider, requested_at) VALUES (?, ?)",
                    (self.provider.name, to_iso(now)),
                )
                reservation_ids.append(int(cursor.lastrowid))
        return reservation_ids

    def _available_request_slots(self, now: datetime) -> int:
        window_start = now - timedelta(seconds=60)
        row = self.db.fetchone(
            "SELECT COUNT(*) AS c FROM provider_requests WHERE provider = ? AND requested_at > ?",
            (self.provider.name, to_iso(window_start)),
        )
        used = int(row["c"]) if row else 0
        return max(0, self._request_limit() - used)

    def _reserve_refresh_requests(self, now: datetime, requested: int) -> list[int]:
        if requested <= 0:
            return []
        limit = self._request_limit()
        window_start = now - timedelta(seconds=60)
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM provider_requests WHERE provider != ? AND requested_at < ?",
                (BIRDEYE_HOLDER_LABEL, to_iso(now - timedelta(minutes=10))),
            )
            conn.execute(
                "DELETE FROM provider_requests WHERE provider = ? AND requested_at < ?",
                (BIRDEYE_HOLDER_LABEL, to_iso(now - timedelta(days=45))),
            )
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM provider_requests WHERE provider = ? AND requested_at > ?",
                (self.provider.name, to_iso(window_start)),
            ).fetchone()
            used = int(row["c"]) if row else 0
            granted = min(int(requested), max(0, limit - used))
            reservation_ids: list[int] = []
            for _ in range(granted):
                cursor = conn.execute(
                    "INSERT INTO provider_requests(provider, requested_at) VALUES (?, ?)",
                    (self.provider.name, to_iso(now)),
                )
                reservation_ids.append(int(cursor.lastrowid))
            return reservation_ids

    def _finalize_request_reservations(
        self,
        reservation_ids: list[int],
        requests_used: Any,
        now: datetime,
    ) -> None:
        """Replace only this call's conservative reservations with known usage."""
        if type(requests_used) is not int or requests_used < 0:
            return
        reserved = len(reservation_ids)
        if requests_used < reserved:
            unused_ids = reservation_ids[requests_used:]
            if not unused_ids:
                return
            placeholders = ", ".join("?" for _ in unused_ids)
            with self.db.transaction(immediate=True) as conn:
                conn.execute(
                    f"DELETE FROM provider_requests WHERE provider = ? AND id IN ({placeholders})",
                    (self.provider.name, *unused_ids),
                )
            return
        if requests_used > reserved:
            with self.db.transaction(immediate=True) as conn:
                for _ in range(requests_used - reserved):
                    conn.execute(
                        "INSERT INTO provider_requests(provider, requested_at) VALUES (?, ?)",
                        (self.provider.name, to_iso(now)),
                    )

    @staticmethod
    def _sanitize_errors(errors: list[str]) -> list[str]:
        safe: list[str] = []
        for error in errors[:20]:
            text = " ".join(str(error).split())[:300]
            if text:
                safe.append(text)
        return safe

    def _market_page_request_count(self, batch: ProviderBatch | None) -> int:
        if self.provider.synthetic:
            return 0
        if batch is not None:
            used = getattr(batch, "requests_used", None)
            if isinstance(used, int) and not isinstance(used, bool) and used >= 0:
                return used
        used = getattr(self.provider, "_requests_used", None)
        if isinstance(used, int) and not isinstance(used, bool) and used >= 0:
            return used
        return 0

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
            "evaluated_decisions": [],
            "queued_pool_ids": [],
            "deferred_pool_ids": [],
            "excluded_pool_ids": [],
            "deferred_pools": [],
            "excluded_pools": [],
            "page_overflow": 0,
            "queue_depth": 0,
            "refresh_attempted": 0,
            "refreshed_pool_ids": [],
            "refresh_failed_pool_ids": [],
            "refresh_failures": [],
            "refresh_deferred_pool_ids": [],
            "refresh_deferred": 0,
            "smoke_no_refresh_pool_ids": [],
            "smoke_no_refresh": 0,
            "market_page_requests": 0,
            "authority_lookup_requests": 0,
            "authority_rpc_lookups": 0,
            "authority_lookup_pool_ids": [],
            "authority_lookup_pool_count": 0,
            "holder_enrichment_requests": 0,
            "holder_enrichment_pool_ids": [],
            "holder_enrichment_success_pool_ids": [],
            "holder_enrichment_failures": [],
            "holder_enrichment_skipped": [],
            "holder_compute_unit_usage": {},
            "partial_reasons": [],
            "warnings": [],
            "complete": False,
        }

    def _pending_queue_rows(self) -> list[Any]:
        return self.db.fetchall(
            """
            SELECT * FROM pool_evaluation_queue
            WHERE provider = ? AND synthetic = ? AND status = 'PENDING'
            ORDER BY queued_at ASC, id ASC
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
    ) -> tuple[bool, str]:
        raw = snapshot.raw if isinstance(snapshot.raw, dict) else {}
        source_created = raw.get("source_created_at")
        source_created = source_created if isinstance(source_created, str) else None
        snapshot_json = json_dumps(snapshot.serializable())
        synthetic_flag = 1 if snapshot.synthetic else 0
        existing = conn.execute(
            """
            SELECT id, status, first_seen_at, token_address FROM pool_evaluation_queue
            WHERE provider = ? AND chain = ? AND pool_address = ?
            """,
            (self.provider.name, snapshot.chain, snapshot.pair_address),
        ).fetchone()
        if existing is None:
            max_size = max(1, int(self.config.app.max_queue_size))
            total_row = conn.execute(
                """
                SELECT COUNT(*) AS c FROM pool_evaluation_queue
                WHERE provider = ? AND synthetic = ?
                """,
                (self.provider.name, synthetic_flag),
            ).fetchone()
            total = int(total_row["c"]) if total_row else 0
            if total >= max_size:
                excess = total - max_size + 1
                victims = conn.execute(
                    """
                    SELECT id FROM pool_evaluation_queue
                    WHERE provider = ? AND synthetic = ? AND status != 'PENDING'
                    ORDER BY COALESCE(evaluated_at, queued_at, observed_at) ASC, id ASC
                    LIMIT ?
                    """,
                    (self.provider.name, synthetic_flag, excess),
                ).fetchall()
                for victim in victims:
                    conn.execute(
                        "DELETE FROM pool_evaluation_queue WHERE id = ?",
                        (int(victim["id"]),),
                    )
                total_row = conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM pool_evaluation_queue
                    WHERE provider = ? AND synthetic = ?
                    """,
                    (self.provider.name, synthetic_flag),
                ).fetchone()
                total = int(total_row["c"]) if total_row else 0
            if total >= max_size:
                return False, "QUEUE_LIMIT_EXCEEDED"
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
            return True, "QUEUED"
        if str(existing["status"]) == "PENDING":
            if str(existing["token_address"]) != snapshot.token_address:
                return True, "PENDING_TOKEN_MISMATCH"
            return True, "PENDING_EXISTING"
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
        return True, "REQUEUED"

    def _insert_snapshot_version(
        self,
        conn: Any,
        scan_id: int,
        snapshot: TokenSnapshot,
    ) -> int:
        existing = conn.execute(
            """
            SELECT id FROM snapshots
            WHERE scan_id = ? AND chain = ? AND pair_address = ?
            """,
            (scan_id, snapshot.chain, snapshot.pair_address),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])
        cursor = conn.execute(
            """
            INSERT INTO snapshots(
                scan_id, chain, token_address, pair_address, symbol, name, source,
                synthetic, observed_at, fetched_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scan_id, snapshot.chain, snapshot.token_address, snapshot.pair_address,
                snapshot.symbol, snapshot.name, snapshot.source, 1 if snapshot.synthetic else 0,
                to_iso(snapshot.observed_at), to_iso(snapshot.fetched_at),
                json_dumps(snapshot.serializable()),
            ),
        )
        return int(cursor.lastrowid)

    def _select_queue_rows(
        self,
        pending_rows: list[Any],
        *,
        max_items: int,
        open_pool_key: str | None,
        fresh_keys: set[str],
        refresh_supported: bool,
        refresh_slots: int,
        include_non_fresh: bool = True,
    ) -> tuple[list[Any], list[str], list[str]]:
        if max_items <= 0 or not pending_rows:
            return [], [], []
        ordered_rows = list(pending_rows)
        if open_pool_key:
            open_rows = [
                row for row in pending_rows
                if f"{row['chain']}:{row['pool_address']}" == open_pool_key
            ]
            if open_rows:
                ordered_rows = open_rows + [
                    row for row in pending_rows
                    if f"{row['chain']}:{row['pool_address']}" != open_pool_key
                ]
        selected: list[Any] = []
        refresh_needed: list[str] = []
        refresh_deferred: list[str] = []
        slots = max(0, int(refresh_slots))
        for row in ordered_rows:
            if len(selected) >= max_items:
                break
            key = f"{row['chain']}:{row['pool_address']}"
            if key in fresh_keys:
                selected.append(row)
                continue
            if not include_non_fresh:
                continue
            if refresh_supported:
                if slots > 0:
                    selected.append(row)
                    refresh_needed.append(key)
                    slots -= 1
                else:
                    refresh_deferred.append(key)
                continue
            selected.append(row)
        return selected, refresh_needed, refresh_deferred

    async def _enrich_snapshot_authorities(
        self,
        snapshot: TokenSnapshot,
        now: datetime,
        cache: dict[str, Any],
        stats: dict[str, Any] | None = None,
    ) -> TokenSnapshot:
        if self.mint_account_source is None:
            return snapshot
        address = snapshot.token_address
        if address not in cache:
            if stats is not None:
                stats["requests"] = int(stats.get("requests", 0)) + 1
                stats.setdefault("pool_ids", []).append(snapshot.pair_key)
            cache[address] = await fetch_mint_account_info(
                self.mint_account_source, address, now
            )
        return apply_mint_account_evidence(snapshot, cache[address], now)

    async def _enrich_snapshot_solana_holder(
        self,
        snapshot: TokenSnapshot,
        now: datetime,
        mint_cache: dict[str, Any],
        cache: dict[str, HolderConcentrationFetch],
        stats: dict[str, Any],
    ) -> TokenSnapshot:
        if self.solana_holder_source is None:
            return snapshot
        if snapshot.synthetic or snapshot.chain != "solana":
            stats.setdefault("skipped", []).append(
                {"pool_id": snapshot.pair_key, "reason": "SOLANA_HOLDER_LIVE_DATA_ONLY"}
            )
            return snapshot
        usable, _ = snapshot.field_is_usable(
            "top10_holder_pct", now, self.config.app.stale_after_seconds,
            expected_chain="solana", expected_token_address=snapshot.token_address,
            expected_pair_address=snapshot.pair_address,
        )
        if usable:
            return snapshot
        mint = snapshot.token_address
        result = cache.get(mint)
        if result is None:
            if int(stats.get("mints", 0)) >= int(
                self.config.mint_authority_rpc.holder_max_mints_per_scan
            ):
                stats.setdefault("skipped", []).append(
                    {"pool_id": snapshot.pair_key, "reason": "SOLANA_HOLDER_PER_SCAN_MINT_CAP"}
                )
                return snapshot
            stats["mints"] = int(stats.get("mints", 0)) + 1
            stats.setdefault("pool_ids", []).append(snapshot.pair_key)
            fetch = mint_cache.get(mint)
            owner_program = getattr(fetch, "owner_program", None) if fetch is not None else None
            data = getattr(fetch, "data", None) if fetch is not None else None
            fetch_error = getattr(fetch, "error", None) if fetch is not None else "MINT_ACCOUNT_FETCH_MISSING"
            if fetch_error or not isinstance(data, (bytes, bytearray)) or not owner_program:
                result = HolderConcentrationFetch(
                    mint_address=mint,
                    source="configured_rpc",
                    endpoint="configured_rpc",
                    observed_at=now,
                    owner_program=owner_program,
                    error=(str(fetch_error)[:160] if fetch_error else "MINT_ACCOUNT_DATA_UNAVAILABLE"),
                )
            elif mint == "So11111111111111111111111111111111111111112":
                result = HolderConcentrationFetch(
                    mint_address=mint,
                    source="configured_rpc",
                    endpoint="configured_rpc",
                    observed_at=now,
                    owner_program=owner_program,
                    error="WRAPPED_SOL_NATIVE_MINT_UNSUPPORTED",
                )
            else:
                try:
                    parsed_mint = parse_spl_mint_account(bytes(data), owner_program)
                    if not parsed_mint.is_initialized:
                        raise ValueError("UNINITIALIZED_MINT")
                    if parsed_mint.has_unreviewed_extensions:
                        raise ValueError("TOKEN_2022_UNSUPPORTED_MINT_EXTENSION")
                    method = getattr(self.solana_holder_source, "get_top10_concentration", None)
                    if not callable(method):
                        raise ValueError("SOLANA_HOLDER_SOURCE_METHOD_MISSING")
                    timeout = float(getattr(self.solana_holder_source, "timeout_seconds", 10.0))
                    result = await asyncio.wait_for(
                        method(mint, parsed_mint.owner_program, parsed_mint.decimals, now),
                        timeout=max(2.0, timeout * 2.0 + 1.0),
                    )
                    if not isinstance(result, HolderConcentrationFetch):
                        raise ValueError("SOLANA_HOLDER_SOURCE_RESULT_INVALID")
                except TimeoutError:
                    result = HolderConcentrationFetch(
                        mint_address=mint,
                        source="configured_rpc",
                        endpoint="configured_rpc",
                        observed_at=now,
                        owner_program=owner_program,
                        error="SOLANA_HOLDER_TIMEOUT",
                    )
                except Exception as exc:
                    reason = str(exc).split(":", 1)[0][:120] or type(exc).__name__
                    result = HolderConcentrationFetch(
                        mint_address=mint,
                        source="configured_rpc",
                        endpoint="configured_rpc",
                        observed_at=now,
                        owner_program=owner_program,
                        error=f"SOLANA_HOLDER_VALIDATION_ERROR:{reason}",
                    )
            cache[mint] = result
            stats["rpc_requests"] = int(stats.get("rpc_requests", 0)) + int(result.requests_used)
            if not result.ok:
                stats.setdefault("failures", []).append(
                    {"pool_id": snapshot.pair_key, "reason": result.error or "SOLANA_HOLDER_UNKNOWN"}
                )
            else:
                stats.setdefault("success_pool_ids", []).append(snapshot.pair_key)
        return apply_holder_concentration_evidence(snapshot, result, now)

    def _reserve_birdeye_holder_request(self, now: datetime) -> str | None:
        """Reserve one bounded monthly-CU and 1-rps Holder request before I/O."""

        cfg = self.config.birdeye_holder
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM provider_requests WHERE provider = ? AND requested_at < ?",
                (BIRDEYE_HOLDER_LABEL, to_iso(now - timedelta(days=45))),
            )
            used_row = conn.execute(
                "SELECT COUNT(*) AS c FROM provider_requests WHERE provider = ? AND requested_at >= ?",
                (BIRDEYE_HOLDER_LABEL, to_iso(month_start)),
            ).fetchone()
            used_requests = int(used_row["c"]) if used_row else 0
            budget_requests = int(cfg.monthly_compute_unit_budget) // BIRDEYE_HOLDER_COST_CU
            if used_requests >= budget_requests:
                return "BIRDEYE_HOLDER_MONTHLY_CU_BUDGET_EXHAUSTED"
            rps_row = conn.execute(
                "SELECT COUNT(*) AS c FROM provider_requests WHERE provider = ? AND requested_at > ?",
                (BIRDEYE_HOLDER_LABEL, to_iso(now - timedelta(seconds=1))),
            ).fetchone()
            if int(rps_row["c"] if rps_row else 0) >= BIRDEYE_HOLDER_MAX_RPS:
                return "BIRDEYE_HOLDER_RATE_LIMITED_1_RPS"
            conn.execute(
                "INSERT INTO provider_requests(provider, requested_at) VALUES (?, ?)",
                (BIRDEYE_HOLDER_LABEL, to_iso(now)),
            )
        return None

    def _holder_monthly_usage(self, now: datetime) -> dict[str, int]:
        cfg = self.config.birdeye_holder
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        row = self.db.fetchone(
            "SELECT COUNT(*) AS c FROM provider_requests WHERE provider = ? AND requested_at >= ?",
            (BIRDEYE_HOLDER_LABEL, to_iso(month_start)),
        )
        requests = int(row["c"]) if row else 0
        used_cu = requests * BIRDEYE_HOLDER_COST_CU
        return {
            "request_count_this_month": requests,
            "compute_units_used": used_cu,
            "compute_units_per_request": BIRDEYE_HOLDER_COST_CU,
            "monthly_compute_unit_budget": int(cfg.monthly_compute_unit_budget),
            "compute_units_remaining": max(0, int(cfg.monthly_compute_unit_budget) - used_cu),
            "max_requests_per_scan": int(cfg.max_requests_per_scan),
            "max_requests_per_second": BIRDEYE_HOLDER_MAX_RPS,
        }

    async def _enrich_snapshot_holder(
        self,
        snapshot: TokenSnapshot,
        now: datetime,
        stats: dict[str, Any],
    ) -> TokenSnapshot:
        cfg = self.config.birdeye_holder
        if self.holder_source is None or not cfg.enabled:
            return snapshot
        if self.smoke_mode:
            stats.setdefault("skipped", []).append(
                {"pool_id": snapshot.pair_key, "reason": "BIRDEYE_HOLDER_DISABLED_IN_SMOKE_MODE"}
            )
            return snapshot
        if snapshot.synthetic or snapshot.chain != "solana":
            stats.setdefault("skipped", []).append(
                {"pool_id": snapshot.pair_key, "reason": "BIRDEYE_HOLDER_LIVE_SOLANA_ONLY"}
            )
            return snapshot
        usable, _ = snapshot.field_is_usable(
            "top10_holder_pct", now, self.config.app.stale_after_seconds,
            expected_chain="solana", expected_token_address=snapshot.token_address,
            expected_pair_address=snapshot.pair_address,
        )
        if usable:
            return snapshot
        if int(stats.get("requests", 0)) >= int(cfg.max_requests_per_scan):
            stats.setdefault("skipped", []).append(
                {"pool_id": snapshot.pair_key, "reason": "BIRDEYE_HOLDER_PER_SCAN_CAP"}
            )
            return snapshot
        reservation_error = self._reserve_birdeye_holder_request(now)
        if reservation_error:
            stats.setdefault("failures", []).append(
                {"pool_id": snapshot.pair_key, "reason": reservation_error}
            )
            return snapshot
        stats["requests"] = int(stats.get("requests", 0)) + 1
        stats.setdefault("pool_ids", []).append(snapshot.pair_key)
        try:
            result = await asyncio.to_thread(
                self.holder_source.get_top10_wallet_concentration,
                snapshot.token_address,
                now,
            )
        except Exception:
            stats.setdefault("failures", []).append(
                {"pool_id": snapshot.pair_key, "reason": "BIRDEYE_HOLDER_CLIENT_ERROR"}
            )
            return snapshot
        if not getattr(result, "ok", False) or getattr(result, "value_pct", None) is None:
            reason = str(getattr(result, "reason", "BIRDEYE_HOLDER_UNKNOWN"))[:100]
            stats.setdefault("failures", []).append(
                {"pool_id": snapshot.pair_key, "reason": reason}
            )
            return snapshot
        snapshot.fields["top10_holder_pct"] = FieldValue(
            value=float(result.value_pct),
            observed_at=ensure_utc(result.observed_at),
            source=str(getattr(result, "provider", BIRDEYE_HOLDER_LABEL)),
            synthetic=False,
            verified=True,
            note=(
                "Birdeye wallet-mode top-10 balance concentration; 30 CU/request. "
                "Holder balances do not establish trade activity or wallet identity beyond owner aggregation."
            ),
            chain="solana",
            token_address=snapshot.token_address,
            pair_address=snapshot.pair_address,
            endpoint=str(getattr(result, "endpoint", "/defi/v3/token/holder")),
            query=getattr(result, "query", None),
            raw_hash=getattr(result, "raw_hash", None),
        )
        snapshot.fetched_at = max(snapshot.fetched_at, ensure_utc(result.observed_at))
        stats.setdefault("success_pool_ids", []).append(snapshot.pair_key)
        return snapshot

    @staticmethod
    def _refresh_failure_decision(
        decision: RiskDecision, failure_reason: str
    ) -> RiskDecision:
        reasons = list(decision.reasons)
        for extra in ("PENDING_REFRESH_FAILED", f"REFRESH_FAILURE:{failure_reason}"):
            if extra not in reasons:
                reasons.append(extra)
        label = decision.label
        if label == "PAPER_BUY_CANDIDATE":
            label = "HOLD_INSUFFICIENT_DATA"
        return decision.model_copy(update={"label": label, "reasons": reasons})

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
        authority_cache: dict[str, Any] = {}
        authority_stats: dict[str, Any] = {"requests": 0, "pool_ids": []}
        holder_rpc_cache: dict[str, HolderConcentrationFetch] = {}
        holder_rpc_stats: dict[str, Any] = {
            "mints": 0, "rpc_requests": 0, "pool_ids": [],
            "success_pool_ids": [], "failures": [], "skipped": [],
        }
        holder_stats: dict[str, Any] = {
            "requests": 0, "pool_ids": [], "success_pool_ids": [],
            "failures": [], "skipped": [],
        }

        try:
            self._mark_orphans(now)
            scan_id = self._create_scan(now, trigger)
            fetch_reservation_ids = self._reserve_requests(now)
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
                self._finalize_request_reservations(
                    fetch_reservation_ids, getattr(batch, "requests_used", None), now
                )
            coverage["market_page_requests"] = self._market_page_request_count(batch)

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

                current_versions: dict[str, tuple[int, TokenSnapshot]] = {}
                current_failures: dict[str, str] = {}
                for snapshot_index in range(len(current_snapshots)):
                    snapshot = current_snapshots[snapshot_index]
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
                            accepted, queue_reason = self._queue_upsert(
                                conn, snapshot, scan_id, now, first_seen_at
                            )
                            if not accepted:
                                coverage["excluded_pools"].append(
                                    {"pool_id": snapshot.pair_key, "reason": queue_reason}
                                )
                                continue
                            snapshot_id = self._insert_snapshot_version(conn, scan_id, snapshot)
                        current_versions[snapshot.pair_key] = (snapshot_id, snapshot)
                        if queue_reason == "PENDING_TOKEN_MISMATCH":
                            current_failures[snapshot.pair_key] = "REFRESH_TOKEN_MISMATCH"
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
                refresh_supported = (
                    False if self.smoke_mode else callable(getattr(self.provider, "refresh_pools", None))
                )
                refresh_slots = self._available_request_slots(now) if refresh_supported else 0
                selected_rows, refresh_requested_keys, refresh_deferred_keys = self._select_queue_rows(
                    self._pending_queue_rows(),
                    max_items=(
                        min(int(self.config.app.max_tokens_per_scan), 12)
                        if self.smoke_mode
                        else int(self.config.app.max_tokens_per_scan)
                    ),
                    open_pool_key=open_pool_key,
                    fresh_keys=set(current_versions.keys()),
                    refresh_supported=refresh_supported,
                    refresh_slots=refresh_slots,
                    include_non_fresh=not self.smoke_mode,
                )
                refreshed_versions: dict[str, tuple[int, TokenSnapshot]] = {}
                refresh_failures: dict[str, str] = {}
                if not refresh_supported and not self.smoke_mode:
                    for row in selected_rows:
                        key = f"{row['chain']}:{row['pool_address']}"
                        if key not in current_versions:
                            refresh_failures[key] = "REFRESH_UNSUPPORTED"
                refresh_reservation_ids: list[int] = []
                if refresh_requested_keys:
                    refresh_reservation_ids = self._reserve_refresh_requests(
                        now, len(refresh_requested_keys)
                    )
                    granted = len(refresh_reservation_ids)
                    if granted < len(refresh_requested_keys):
                        dropped = refresh_requested_keys[granted:]
                        refresh_requested_keys = refresh_requested_keys[:granted]
                        dropped_set = set(dropped)
                        refresh_deferred_keys.extend(dropped)
                        selected_rows = [
                            row for row in selected_rows
                            if f"{row['chain']}:{row['pool_address']}" not in dropped_set
                        ]
                refresh_attempted_keys = list(refresh_requested_keys)
                if refresh_requested_keys:
                    refresh_rows_by_key = {
                        f"{row['chain']}:{row['pool_address']}": row
                        for row in selected_rows
                    }
                    refresh_addresses = [
                        str(refresh_rows_by_key[key]["pool_address"])
                        for key in refresh_requested_keys
                    ]
                    refresh_batch: ProviderBatch | None = None
                    refresh_errors: list[str] = []
                    refresh_fn = getattr(self.provider, "refresh_pools")
                    try:
                        refresh_batch = await asyncio.wait_for(
                            refresh_fn(
                                "solana",
                                refresh_addresses,
                                now,
                                request_budget=len(refresh_requested_keys),
                            ),
                            timeout=max(
                                15.0,
                                float(provider_timeout) * (len(refresh_addresses) + 1) + 5.0,
                            ),
                        )
                    except TimeoutError:
                        errors.append("POOL_REFRESH_TIMEOUT")
                        refresh_errors = ["POOL_REFRESH_TIMEOUT"]
                    except ProviderError as exc:
                        message = str(exc)
                        errors.append(message)
                        refresh_errors = [message]
                    except Exception as exc:
                        message = f"POOL_REFRESH_PROVIDER_ERROR_{type(exc).__name__}"
                        errors.append(message)
                        refresh_errors = [message]
                    if refresh_batch is not None:
                        self._finalize_request_reservations(
                            refresh_reservation_ids,
                            getattr(refresh_batch, "requests_used", None),
                            now,
                        )
                        refresh_raw_to_id, refresh_raw_stored, refresh_persist_errors = (
                            self._persist_raw_responses(refresh_batch, scan_id, now)
                        )
                        raw_ref_to_id.update(refresh_raw_to_id)
                        raw_stored += refresh_raw_stored
                        meta["raw_responses_stored"] = raw_stored
                        errors.extend(refresh_persist_errors)
                        if refresh_batch.source and not meta.get("provider_source"):
                            meta["provider_source"] = refresh_batch.source
                        if refresh_batch.synthetic != self.provider.synthetic:
                            errors.append("REFRESH_PROVIDER_SYNTHETIC_FLAG_MISMATCH")
                        refresh_errors = self._sanitize_errors(list(refresh_batch.errors))
                        errors.extend(refresh_errors)
                        if refresh_batch.ohlcv_series:
                            refresh_ohlcv, refresh_ohlcv_errors = self._persist_ohlcv(
                                refresh_batch, scan_id, raw_ref_to_id, now
                            )
                            ohlcv_stored += refresh_ohlcv
                            errors.extend(refresh_ohlcv_errors)
                        for candidate in refresh_batch.snapshots:
                            try:
                                refreshed = TokenSnapshot.model_validate(candidate.model_dump())
                            except Exception:
                                errors.append("MALFORMED_REFRESH_SNAPSHOT_SKIPPED")
                                continue
                            key = refreshed.pair_key
                            if key not in refresh_requested_keys:
                                errors.append(f"REFRESH_SNAPSHOT_NOT_REQUESTED:{key}")
                                continue
                            row = refresh_rows_by_key[key]
                            if refreshed.synthetic != self.provider.synthetic:
                                refresh_failures[key] = "REFRESH_SNAPSHOT_SYNTHETIC_FLAG_MISMATCH"
                                continue
                            if refreshed.fetched_at > now + timedelta(seconds=60):
                                refresh_failures[key] = "REFRESH_SNAPSHOT_TIMESTAMP_IN_FUTURE"
                                continue
                            if refreshed.token_address != str(row["token_address"]):
                                refresh_failures[key] = "REFRESH_TOKEN_MISMATCH"
                                continue
                            try:
                                with self.db.transaction(immediate=True) as conn:
                                    self._record_pool_discovery(conn, refreshed, scan_id, now)
                                    refreshed_snapshot_id = self._insert_snapshot_version(
                                        conn, scan_id, refreshed
                                    )
                            except Exception:
                                errors.append("REFRESH_SNAPSHOT_PERSIST_FAILED")
                                refresh_failures[key] = "REFRESH_SNAPSHOT_PERSIST_FAILED"
                                continue
                            refreshed_versions[key] = (refreshed_snapshot_id, refreshed)
                    for key in refresh_requested_keys:
                        if key in refreshed_versions or key in refresh_failures:
                            continue
                        reason = "NO_VALID_REFRESH_OBSERVATION"
                        if refresh_errors:
                            address = key.split(":", 1)[-1]
                            specific = next(
                                (item for item in refresh_errors if address in item),
                                refresh_errors[0],
                            )
                            reason = specific[:200]
                        refresh_failures[key] = reason
                all_refresh_failures = dict(refresh_failures)
                for key, reason in current_failures.items():
                    all_refresh_failures.setdefault(key, reason)
                for key, reason in sorted(all_refresh_failures.items()):
                    if not any(key in item for item in errors):
                        errors.append(f"POOL_REFRESH_FAILED:{key}:{reason}"[:300])

                evaluated_pool_ids: list[str] = []
                evaluated_decisions: list[dict[str, Any]] = []
                for row in selected_rows:
                    pool_key = f"{row['chain']}:{row['pool_address']}"
                    failure_reason = all_refresh_failures.get(pool_key)
                    snapshot: TokenSnapshot | None = None
                    snapshot_id: int | None = None
                    decision_mode = "STORED_FALLBACK"
                    if pool_key in refreshed_versions:
                        snapshot_id, snapshot = refreshed_versions[pool_key]
                        decision_mode = "POOL_REFRESH"
                    elif pool_key in current_versions:
                        snapshot_id, snapshot = current_versions[pool_key]
                        decision_mode = "CURRENT_DISCOVERY_FAILED" if failure_reason else "CURRENT_DISCOVERY"
                    else:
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
                        decision_mode = (
                            "REFRESH_FAILED_FALLBACK" if failure_reason else "STORED_FALLBACK"
                        )
                        try:
                            with self.db.transaction(immediate=True) as conn:
                                snapshot_id = self._insert_snapshot_version(conn, scan_id, snapshot)
                        except Exception:
                            errors.append("QUEUED_SNAPSHOT_PERSIST_FAILED")
                            coverage["excluded_pools"].append(
                                {"pool_id": pool_key, "reason": "QUEUED_SNAPSHOT_PERSIST_FAILED"}
                            )
                            continue
                    if snapshot is None or snapshot_id is None:
                        continue
                    if self.mint_account_source is not None:
                        before_authorities = snapshot.model_copy(deep=True)
                        snapshot = await self._enrich_snapshot_authorities(
                            snapshot, now, authority_cache, authority_stats
                        )
                        try:
                            with self.db.transaction(immediate=True) as conn:
                                conn.execute(
                                    "UPDATE snapshots SET payload_json = ?, fetched_at = ? WHERE id = ?",
                                    (
                                        json_dumps(snapshot.serializable()),
                                        to_iso(snapshot.fetched_at),
                                        snapshot_id,
                                    ),
                                )
                                conn.execute(
                                    """
                                    UPDATE pool_evaluation_queue
                                    SET snapshot_json = ?
                                    WHERE id = ? AND status = 'PENDING'
                                    """,
                                    (
                                        json_dumps(snapshot.serializable()),
                                        int(row["id"]),
                                    ),
                                )
                        except Exception:
                            errors.append("AUTHORITY_EVIDENCE_PERSIST_FAILED")
                            # Evidence that could not be durably tied to this snapshot must
                            # not be used by the in-memory paper risk decision either.
                            snapshot = before_authorities
                    before_rpc_holder_snapshot = snapshot.model_copy(deep=True)
                    before_rpc_holder_json = json_dumps(before_rpc_holder_snapshot.serializable())
                    snapshot = await self._enrich_snapshot_solana_holder(
                        snapshot, now, authority_cache, holder_rpc_cache, holder_rpc_stats
                    )
                    if json_dumps(snapshot.serializable()) != before_rpc_holder_json:
                        try:
                            with self.db.transaction(immediate=True) as conn:
                                conn.execute(
                                    "UPDATE snapshots SET payload_json = ?, fetched_at = ? WHERE id = ?",
                                    (json_dumps(snapshot.serializable()), to_iso(snapshot.fetched_at), snapshot_id),
                                )
                                conn.execute(
                                    "UPDATE pool_evaluation_queue SET snapshot_json = ? WHERE id = ? AND status = 'PENDING'",
                                    (json_dumps(snapshot.serializable()), int(row["id"])),
                                )
                        except Exception:
                            errors.append("SOLANA_HOLDER_EVIDENCE_PERSIST_FAILED")
                            holder_rpc_stats.setdefault("failures", []).append(
                                {"pool_id": snapshot.pair_key, "reason": "EVIDENCE_PERSIST_FAILED"}
                            )
                            holder_rpc_stats["success_pool_ids"] = [
                                key for key in holder_rpc_stats.get("success_pool_ids", [])
                                if key != snapshot.pair_key
                            ]
                            snapshot = before_rpc_holder_snapshot
                    before_holder_snapshot = snapshot.model_copy(deep=True)
                    before_holder = json_dumps(before_holder_snapshot.serializable())
                    snapshot = await self._enrich_snapshot_holder(snapshot, now, holder_stats)
                    if json_dumps(snapshot.serializable()) != before_holder:
                        enriched_snapshot = snapshot
                        try:
                            with self.db.transaction(immediate=True) as conn:
                                conn.execute(
                                    "UPDATE snapshots SET payload_json = ?, fetched_at = ? WHERE id = ?",
                                    (
                                        json_dumps(enriched_snapshot.serializable()),
                                        to_iso(enriched_snapshot.fetched_at),
                                        snapshot_id,
                                    ),
                                )
                                conn.execute(
                                    "UPDATE pool_evaluation_queue SET snapshot_json = ? WHERE id = ? AND status = 'PENDING'",
                                    (json_dumps(enriched_snapshot.serializable()), int(row["id"])),
                                )
                        except Exception:
                            errors.append("HOLDER_EVIDENCE_PERSIST_FAILED")
                            holder_stats.setdefault("failures", []).append(
                                {"pool_id": snapshot.pair_key, "reason": "HOLDER_EVIDENCE_PERSIST_FAILED"}
                            )
                            holder_stats["success_pool_ids"] = [
                                key for key in holder_stats.get("success_pool_ids", [])
                                if key != snapshot.pair_key
                            ]
                            # A value that could not be durably tied to its provenance
                            # must not participate in the paper risk decision.
                            snapshot = before_holder_snapshot
                    decision = self.risk.assess(snapshot, now, snapshot_id=snapshot_id)
                    if (
                        self.paper.require_live_quotes
                        and decision.label == "HOLD_INSUFFICIENT_DATA"
                        and decision.missing_critical == ["estimated_price_impact_pct"]
                    ):
                        impact_result = self.paper.fetch_risk_price_impact(
                            snapshot=snapshot, now=now
                        )
                        old_impact_field = snapshot.fields.get("estimated_price_impact_pct")
                        old_fetched_at = snapshot.fetched_at
                        old_impact_evidence = snapshot.raw.get("risk_price_impact_quote")
                        snapshot.raw["risk_price_impact_quote"] = impact_result["evidence"]
                        if impact_result["ok"]:
                            quote_result = impact_result["quote"]
                            assert quote_result is not None and quote_result.observed_at is not None
                            provider_impact = float(impact_result["provider_price_impact_pct"])
                            risk_impact = float(impact_result["risk_price_impact_pct"])
                            snapshot.fields["estimated_price_impact_pct"] = FieldValue(
                                value=risk_impact,
                                observed_at=quote_result.observed_at,
                                source=quote_result.provider,
                                synthetic=False,
                                verified=True,
                                note=(
                                    f"Provider signed priceImpact {provider_impact:.6g}% for a "
                                    "$1,000 USDC quote; negative favorable values are floored "
                                    "to 0% for adverse-risk scoring. Quote is not a fill and has "
                                    "no upstream source timestamp."
                                ),
                                chain=snapshot.chain,
                                token_address=snapshot.token_address,
                                pair_address=snapshot.pair_address,
                                endpoint=quote_result.provider,
                                query=(
                                    f"input=USDC;output={snapshot.token_address};"
                                    f"amount_raw={impact_result['amount_raw']}"
                                ),
                                raw_hash=quote_result.raw_hash,
                            )
                            snapshot.fetched_at = max(snapshot.fetched_at, quote_result.observed_at)
                        try:
                            with self.db.transaction(immediate=True) as conn:
                                conn.execute(
                                    "UPDATE snapshots SET payload_json = ?, fetched_at = ? WHERE id = ?",
                                    (
                                        json_dumps(snapshot.serializable()),
                                        to_iso(snapshot.fetched_at),
                                        snapshot_id,
                                    ),
                                )
                                conn.execute(
                                    "UPDATE pool_evaluation_queue SET snapshot_json = ? "
                                    "WHERE id = ? AND status = 'PENDING'",
                                    (json_dumps(snapshot.serializable()), int(row["id"])),
                                )
                        except Exception:
                            errors.append("RISK_IMPACT_EVIDENCE_PERSIST_FAILED")
                            if impact_result["ok"]:
                                if old_impact_field is None:
                                    snapshot.fields.pop("estimated_price_impact_pct", None)
                                else:
                                    snapshot.fields["estimated_price_impact_pct"] = old_impact_field
                                snapshot.fetched_at = old_fetched_at
                            if old_impact_evidence is None:
                                snapshot.raw.pop("risk_price_impact_quote", None)
                            else:
                                snapshot.raw["risk_price_impact_quote"] = old_impact_evidence
                            decision = self.risk.assess(
                                snapshot, now, snapshot_id=snapshot_id
                            )
                        else:
                            if impact_result["ok"]:
                                decision = self.risk.assess(
                                    snapshot, now, snapshot_id=snapshot_id
                                )
                    if failure_reason:
                        decision = self._refresh_failure_decision(decision, failure_reason)
                    try:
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
                            queue_cursor = conn.execute(
                                """
                                UPDATE pool_evaluation_queue
                                SET status = 'EVALUATED', evaluated_scan_id = ?, evaluated_at = ?,
                                    evaluation_count = evaluation_count + 1, last_reason = ?
                                WHERE id = ? AND status = 'PENDING'
                                """,
                                (
                                    scan_id, to_iso(now),
                                    "EVALUATED_REFRESH_FAILED_FALLBACK"
                                    if failure_reason else "EVALUATED",
                                    int(row["id"]),
                                ),
                            )
                            if int(queue_cursor.rowcount or 0) != 1:
                                raise RuntimeError("queue state changed")
                    except Exception:
                        errors.append("QUEUED_SNAPSHOT_PERSIST_FAILED")
                        coverage["excluded_pools"].append(
                            {"pool_id": pool_key, "reason": "QUEUED_SNAPSHOT_PERSIST_FAILED"}
                        )
                        continue
                    counts[decision.label] += 1
                    stored_snapshots[snapshot.pair_key] = (snapshot_id, snapshot)
                    decisions_by_pair[snapshot.pair_key] = decision
                    assessment_ids[snapshot_id] = assessment_id
                    evaluated_pool_ids.append(snapshot.pair_key)
                    evaluated_decisions.append(
                        {
                            "pool_id": snapshot.pair_key,
                            "snapshot_id": snapshot_id,
                            "assessment_id": assessment_id,
                            "observed_at": to_iso(snapshot.observed_at),
                            "fetched_at": to_iso(snapshot.fetched_at),
                            "decision_mode": decision_mode,
                            "label": decision.label,
                            "refresh_failure": failure_reason,
                        }
                    )

                if batch.ohlcv_series:
                    ohlcv_stored, ohlcv_errors = self._persist_ohlcv(batch, scan_id, raw_ref_to_id, now)
                    errors.extend(ohlcv_errors)
                meta["ohlcv_candles_stored"] = ohlcv_stored

                refresh_deferred_set = set(refresh_deferred_keys)
                pending_rows = self._pending_queue_rows()
                pending_reason_by_id: dict[int, str] = {}
                deferred_pools: list[dict[str, Any]] = []
                for pending in pending_rows:
                    pending_key = f"{pending['chain']}:{pending['pool_address']}"
                    if pending_key in refresh_deferred_set:
                        reason = "REFRESH_RATE_BUDGET_DEFERRED"
                    elif self.smoke_mode and pending_key not in current_versions:
                        reason = "SMOKE_NO_PENDING_REFRESH"
                    else:
                        reason = "EVALUATION_CAP_DEFERRED"
                    pending_reason_by_id[int(pending["id"])] = reason
                    deferred_pools.append(
                        {
                            "pool_id": pending_key,
                            "reason": reason,
                            "first_seen_at": pending["first_seen_at"],
                            "queued_at": pending["queued_at"],
                            "evaluation_count": int(pending["evaluation_count"]),
                        }
                    )
                if pending_reason_by_id:
                    with self.db.transaction(immediate=True) as conn:
                        for pending_id, reason in pending_reason_by_id.items():
                            conn.execute(
                                """
                                UPDATE pool_evaluation_queue
                                SET last_reason = ?
                                WHERE id = ? AND status = 'PENDING'
                                """,
                                (reason, pending_id),
                            )
                refresh_deferred_pending = [
                    item["pool_id"] for item in deferred_pools
                    if item["reason"] == "REFRESH_RATE_BUDGET_DEFERRED"
                ]
                smoke_no_refresh_pending = [
                    item["pool_id"] for item in deferred_pools
                    if item["reason"] == "SMOKE_NO_PENDING_REFRESH"
                ]
                current_pool_ids = {snapshot.pair_key for snapshot in current_snapshots}
                evaluated_from_current = sum(
                    1 for pool_id in evaluated_pool_ids if pool_id in current_pool_ids
                )
                refresh_failure_rows = [
                    {"pool_id": key, "reason": reason}
                    for key, reason in sorted(all_refresh_failures.items())
                ]
                coverage.update(
                    {
                        "evaluated": len(evaluated_pool_ids),
                        "evaluated_pool_ids": evaluated_pool_ids,
                        "evaluated_decisions": evaluated_decisions,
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
                        "refresh_attempted": len(refresh_attempted_keys),
                        "refreshed_pool_ids": sorted(refreshed_versions.keys()),
                        "refresh_failed_pool_ids": sorted(all_refresh_failures.keys()),
                        "refresh_failures": refresh_failure_rows,
                        "refresh_deferred_pool_ids": refresh_deferred_pending,
                        "refresh_deferred": len(refresh_deferred_pending),
                        "smoke_no_refresh_pool_ids": smoke_no_refresh_pending,
                        "smoke_no_refresh": len(smoke_no_refresh_pending),
                    }
                )
                partial_reasons: list[str] = []
                if pending_rows:
                    partial_reasons.append("CANDIDATES_DEFERRED_TO_QUEUE")
                if refresh_deferred_pending:
                    partial_reasons.append("REFRESH_RATE_BUDGET_DEFERRED")
                if smoke_no_refresh_pending:
                    partial_reasons.append("SMOKE_NO_PENDING_REFRESH")
                if overflow_count > 0:
                    partial_reasons.append("PROVIDER_PAGE_OVERFLOW_QUEUED")
                elif truncation_warning:
                    partial_reasons.append("PROVIDER_PAGE_TRUNCATION_WARNING")
                if refresh_failure_rows:
                    partial_reasons.append("PENDING_REFRESH_FAILURES")
                queue_limit_excluded = any(
                    item.get("reason") == "QUEUE_LIMIT_EXCEEDED"
                    for item in coverage["excluded_pools"]
                )
                if queue_limit_excluded:
                    partial_reasons.append("QUEUE_LIMIT_EXCEEDED")
                coverage["partial_reasons"] = partial_reasons
                partial = bool(
                    pending_rows
                    or overflow_count > 0
                    or truncation_warning
                    or refresh_failure_rows
                    or queue_limit_excluded
                    or (coverage["excluded"] > 0 and not errors)
                )
                if not batch.snapshots and not errors:
                    errors.append("NO_PAIRS_RETURNED")
                    partial = bool(
                        pending_rows
                        or overflow_count > 0
                        or truncation_warning
                        or refresh_failure_rows
                        or queue_limit_excluded
                    )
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
                exit_quote_context: dict[str, Any] | None = None
                view = self.paper.open_position_view(now, latest_price=None)
                if snapshot is not None and view is not None:
                    if self.paper.require_live_quotes:
                        exit_quote_context = self.paper.fetch_exit_quote(
                            now=now, snapshot=snapshot, position=position
                        )
                        if (
                            exit_quote_context.get("ok")
                            and exit_quote_context.get("price") is not None
                            and exit_quote_context.get("liquidity") is not None
                        ):
                            view = self.paper.open_position_view(
                                now,
                                latest_price=float(exit_quote_context["price"]),
                                latest_liquidity=float(exit_quote_context["liquidity"]),
                                quote_observed_at=str(exit_quote_context.get("observed_at") or to_iso(now)),
                            )
                    else:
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
                    exit_quote=exit_quote_context,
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
            authority_requests = int(authority_stats.get("requests", 0))
            coverage["authority_lookup_requests"] = authority_requests
            coverage["authority_rpc_lookups"] = authority_requests
            authority_pool_ids = list(dict.fromkeys(authority_stats.get("pool_ids", [])))
            coverage["authority_lookup_pool_ids"] = authority_pool_ids
            coverage["authority_lookup_pool_count"] = len(authority_pool_ids)
            coverage["solana_holder_rpc"] = {
                "enabled": bool(self.config.mint_authority_rpc.holder_concentration_enabled),
                "endpoint": "configured_rpc",
                "commitment": "finalized",
                "slot_policy": "EXACT_EQUAL_CONTEXT_SLOTS_ONLY",
                "raw_supply_reconciliation_required": True,
                "mints_attempted": int(holder_rpc_stats.get("mints", 0)),
                "rpc_requests": int(holder_rpc_stats.get("rpc_requests", 0)),
                "max_mints_per_scan": int(self.config.mint_authority_rpc.holder_max_mints_per_scan),
                "pool_ids": list(dict.fromkeys(holder_rpc_stats.get("pool_ids", []))),
                "success_pool_ids": list(dict.fromkeys(holder_rpc_stats.get("success_pool_ids", []))),
                "failures": list(holder_rpc_stats.get("failures", [])),
                "skipped": list(holder_rpc_stats.get("skipped", [])),
            }
            coverage["birdeye_holder"] = {
                "enabled": bool(self.config.birdeye_holder.enabled),
                "credential_configured": bool(
                    self.config.birdeye_holder.api_key
                    and self.config.birdeye_holder.api_key.get_secret_value()
                ),
                "entitlement_status": (
                    "VERIFIED_SUCCESS_THIS_SCAN"
                    if holder_stats.get("success_pool_ids")
                    else "UNVERIFIED"
                ),
                "requests_reserved": int(holder_stats.get("requests", 0)),
                "request_pool_ids": list(dict.fromkeys(holder_stats.get("pool_ids", []))),
                "success_pool_ids": list(dict.fromkeys(holder_stats.get("success_pool_ids", []))),
                "failures": list(holder_stats.get("failures", [])),
                "skipped": list(holder_stats.get("skipped", [])),
                "compute_unit_usage": self._holder_monthly_usage(now),
            }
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
