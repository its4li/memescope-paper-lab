from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime
from typing import Any

from memescope.config import Config, load_config, resolve_database_path
from memescope.db import Database, json_loads
from memescope.models import TokenSnapshot, ensure_utc, parse_iso, to_iso, utcnow
from memescope.paper import PaperEngine
from memescope.providers.base import MarketDataProvider
from memescope.providers.demo import DemoProvider
from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
from memescope.risk import RiskEngine
from memescope.scanner import Scanner
from memescope.solana_mint import SolanaRpcGetAccountInfoSource

REQUIRED_SMOKE_FIELDS = (
    "price_usd",
    "liquidity_usd",
    "volume_24h_usd",
    "buys_24h",
    "sells_24h",
    "pair_created_at",
)
SMOKE_COVERAGE_LIVE = (
    "latest pools returned by provider (first page only, up to 20 pools, pool_created_at "
    "within the recent 48h window); not complete Solana coverage."
)
SMOKE_COVERAGE_SYNTHETIC = (
    "SYNTHETIC_FIXTURE: latest pools returned by provider are deterministic demo fixtures; "
    "not live market data and not a complete Solana pool feed."
)
DEFAULT_SMOKE_DB = "data/memescope-smoke.db"
_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)
_WHITESPACE_PATTERN = re.compile(r"\s+")


def redact_error(value: Any, *, limit: int = 300) -> str:
    """Return a short, single-line error with URLs/userinfo removed."""

    text = _URL_PATTERN.sub("[url]", str(value))
    text = "".join(char if 32 <= ord(char) < 127 or ord(char) > 160 else " " for char in text)
    text = _WHITESPACE_PATTERN.sub(" ", text).strip()
    return text[:limit]


def build_one_shot_config(config: Config) -> Config:
    """One new_pools GET only: no retries, no OHLCV call, no pending refresh."""

    smoke = config.model_copy(deep=True)
    one_shot = config.geckoterminal.model_copy(
        update={"enabled": True, "max_retries": 0, "ohlcv_pools_per_scan": 0}
    )
    smoke.data_mode = "geckoterminal"
    smoke.geckoterminal = one_shot
    return smoke


def _raw_pool_count(raw_rows: list[dict[str, Any]]) -> int | None:
    for row in raw_rows:
        if row.get("kind") != "new_pools" or row.get("status_code") != 200:
            continue
        try:
            payload = json.loads(str(row.get("body_text") or ""))
        except (TypeError, ValueError):
            return None
        data = payload.get("data") if isinstance(payload, dict) else None
        return len(data) if isinstance(data, list) else None
    return None


def _unique_strings(values: list[Any], *, limit: int = 300) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        text = redact_error(value, limit=limit)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def build_smoke_summary(
    *,
    db: Database,
    config: Config,
    provider: MarketDataProvider,
    outcome: Any,
    now: datetime,
    paper: PaperEngine,
) -> dict[str, Any]:
    now = ensure_utc(now)
    data_label = "SYNTHETIC_FIXTURE" if bool(outcome.synthetic) else "LIVE_PROVIDER_DATA"
    scan_row = (
        db.fetchone("SELECT * FROM scans WHERE id = ?", (outcome.scan_id,))
        if outcome.scan_id is not None
        else None
    )
    scan_meta = json_loads(scan_row["meta_json"], {}) if scan_row is not None else {}
    if not isinstance(scan_meta, dict):
        scan_meta = {}
    coverage = (
        scan_meta.get("coverage")
        if isinstance(scan_meta.get("coverage"), dict)
        else outcome.coverage
        if isinstance(getattr(outcome, "coverage", None), dict)
        else {}
    )
    coverage = coverage or {}
    raw_rows: list[dict[str, Any]] = []
    snapshots_rows: list[Any] = []
    assessment_rows: list[dict[str, Any]] = []
    queue_rows: list[dict[str, Any]] = []
    order_rows: list[dict[str, Any]] = []
    position_rows: list[dict[str, Any]] = []
    open_position_count = 0
    if outcome.scan_id is not None:
        raw_rows = [
            dict(row)
            for row in db.fetchall(
                """
                SELECT provider, kind, endpoint, source_url, fetched_at, status_code,
                       sha256, body_text, error, synthetic
                FROM provider_raw_responses WHERE scan_id = ? ORDER BY id ASC
                """,
                (outcome.scan_id,),
            )
        ]
        snapshots_rows = db.fetchall(
            """
            SELECT s.*, p.first_seen_at AS first_seen_at, p.source_created_at AS source_created_at
            FROM snapshots s
            LEFT JOIN pool_discovery p
              ON p.chain = s.chain AND p.pool_address = s.pair_address
            WHERE s.scan_id = ? ORDER BY s.id ASC
            """,
            (outcome.scan_id,),
        )
        assessment_rows = [
            dict(row)
            for row in db.fetchall(
                """
                SELECT id, snapshot_id, chain, token_address, pair_address, symbol,
                       assessed_at, score, label, data_age_seconds,
                       reasons_json, missing_critical_json
                FROM assessments WHERE scan_id = ? ORDER BY id ASC
                """,
                (outcome.scan_id,),
            )
        ]
        provider_name = str(outcome.provider or getattr(provider, "name", ""))
        synthetic_flag = 1 if bool(outcome.synthetic) else 0
        queue_rows = [
            dict(row)
            for row in db.fetchall(
                """
                SELECT * FROM pool_evaluation_queue
                WHERE provider = ? AND synthetic = ?
                  AND (status = 'PENDING' OR evaluated_scan_id = ?)
                ORDER BY queued_at ASC, id ASC
                """,
                (provider_name, synthetic_flag, outcome.scan_id),
            )
        ]
        order_rows = [
            dict(row)
            for row in db.fetchall(
                """
                SELECT DISTINCT o.* FROM orders o
                WHERE o.created_at = ?
                   OR o.snapshot_id IN (SELECT id FROM snapshots WHERE scan_id = ?)
                ORDER BY o.id ASC
                """,
                (to_iso(now), outcome.scan_id),
            )
        ]
        position_rows = [
            dict(row)
            for row in db.fetchall(
                """
                SELECT DISTINCT p.* FROM positions p
                WHERE p.opened_at = ?
                   OR p.entry_snapshot_id IN (SELECT id FROM snapshots WHERE scan_id = ?)
                ORDER BY p.id ASC
                """,
                (to_iso(now), outcome.scan_id),
            )
        ]
        open_row = db.fetchone("SELECT COUNT(*) AS c FROM positions WHERE status = 'OPEN'")
        open_position_count = int(open_row["c"]) if open_row is not None else 0

    outcome_errors = [redact_error(item) for item in (outcome.errors or [])]
    scan_error_chunks = [
        chunk for chunk in str(scan_row["error"] or "").split(" | ") if chunk
    ] if scan_row is not None else []
    provider_errors = _unique_strings(
        list(scan_meta.get("provider_errors") or []) + scan_error_chunks + outcome_errors
    )
    for raw in raw_rows:
        if raw.get("error"):
            provider_errors = _unique_strings(
                provider_errors
                + [f"raw {raw.get('kind')}:{raw.get('status_code')}:{raw.get('error')}"]
            )

    decision_by_pool: dict[str, dict[str, Any]] = {}
    for item in coverage.get("evaluated_decisions") or []:
        if isinstance(item, dict) and isinstance(item.get("pool_id"), str):
            decision_by_pool[item["pool_id"]] = item
    refresh_failure_by_pool: dict[str, str] = {}
    for item in coverage.get("refresh_failures") or []:
        if isinstance(item, dict) and isinstance(item.get("pool_id"), str):
            refresh_failure_by_pool[item["pool_id"]] = str(item.get("reason") or "REFRESH_FAILED")
    deferred_coverage_by_pool: dict[str, dict[str, Any]] = {}
    for item in coverage.get("deferred_pools") or []:
        if isinstance(item, dict) and isinstance(item.get("pool_id"), str):
            deferred_coverage_by_pool[item["pool_id"]] = item
    excluded_coverage_reasons: dict[str, list[str]] = {}
    for item in coverage.get("excluded_pools") or []:
        if isinstance(item, dict) and isinstance(item.get("pool_id"), str):
            excluded_coverage_reasons.setdefault(item["pool_id"], []).append(
                str(item.get("reason") or "EXCLUDED")
            )

    pools_by_id: dict[str, dict[str, Any]] = {}

    def ensure_pool(
        pool_id: str,
        *,
        pair_address: str | None = None,
        token_address: str | None = None,
        symbol: str | None = None,
        source: str | None = None,
        synthetic: bool | None = None,
        first_seen_at: str | None = None,
    ) -> dict[str, Any]:
        normalized = str(pool_id)
        if ":" not in normalized:
            normalized = f"solana:{normalized}"
        if normalized not in pools_by_id:
            chain, _, address = normalized.partition(":")
            pools_by_id[normalized] = {
                "pool_id": normalized,
                "chain": chain or "solana",
                "pool_address": pair_address or address,
                "token_address": token_address,
                "symbol": symbol,
                "source": source,
                "synthetic": bool(synthetic) if synthetic is not None else bool(outcome.synthetic),
                "status": "RECEIVED_UNEVALUATED",
                "evaluated": False,
                "risk_label": None,
                "score": None,
                "score_threshold": float(config.paper.min_score),
                "threshold": float(config.paper.min_score),
                "score_meets_threshold": None,
                "risk_reason_codes": [],
                "risk_reasons": [],
                "missing_critical_fields": [],
                "missing_critical": [],
                "assessment_id": None,
                "snapshot_id": None,
                "assessed_at": None,
                "data_age_seconds": None,
                "decision_mode": None,
                "refresh_failure": None,
                "queue_state": None,
                "queue_defer_reason": None,
                "queue_reason": None,
                "defer_reason": None,
                "exclusion_reason": None,
                "queue_or_exclusion_reason": None,
                "excluded_occurrences": [],
                "queued_at": None,
                "first_seen_at": first_seen_at,
                "evaluation_count": None,
                "provider_errors": [],
                "required_fields": {},
                "available_timestamps": {},
                "_current_snapshot": False,
            }
        record = pools_by_id[normalized]
        if pair_address and not record.get("pool_address"):
            record["pool_address"] = pair_address
        if token_address and not record.get("token_address"):
            record["token_address"] = token_address
        if symbol and not record.get("symbol"):
            record["symbol"] = symbol
        if source and not record.get("source"):
            record["source"] = source
        if first_seen_at and not record.get("first_seen_at"):
            record["first_seen_at"] = first_seen_at
        return record

    def required_fields_for_snapshot(snapshot: TokenSnapshot) -> dict[str, dict[str, Any]]:
        required_fields: dict[str, dict[str, Any]] = {}
        for name in REQUIRED_SMOKE_FIELDS:
            field = snapshot.fields.get(name)
            present = field is not None and field.value is not None
            usable, issue = snapshot.field_is_usable(
                name,
                now,
                int(config.app.stale_after_seconds),
                expected_chain=snapshot.chain,
                expected_token_address=snapshot.token_address,
                expected_pair_address=snapshot.pair_address,
            )
            status = {"present": bool(present), "fresh": bool(usable)}
            if not usable and issue:
                status["issue"] = issue
            required_fields[name] = status
        return required_fields

    for row in snapshots_rows:
        chain = str(row["chain"])
        pair_address = str(row["pair_address"])
        pool_id = f"{chain}:{pair_address}"
        try:
            snapshot = TokenSnapshot.model_validate(json_loads(row["payload_json"], {}))
        except Exception:
            record = ensure_pool(
                pool_id,
                pair_address=pair_address,
                token_address=row["token_address"],
                symbol=row["symbol"],
                first_seen_at=row["first_seen_at"],
            )
            record["parse_error"] = "STORED_SNAPSHOT_INVALID"
            record["snapshot_id"] = int(row["id"])
            record["_current_snapshot"] = True
            record["status"] = "SNAPSHOT_INVALID"
            continue
        record = ensure_pool(
            snapshot.pair_key,
            pair_address=snapshot.pair_address,
            token_address=snapshot.token_address,
            symbol=snapshot.symbol,
            source=snapshot.source,
            synthetic=bool(snapshot.synthetic),
            first_seen_at=row["first_seen_at"],
        )
        record["source"] = snapshot.source
        record["synthetic"] = bool(snapshot.synthetic)
        record["snapshot_id"] = int(row["id"])
        record["_current_snapshot"] = True
        record["required_fields"] = required_fields_for_snapshot(snapshot)
        source_created = row["source_created_at"] or snapshot.raw.get("source_created_at")
        provider_timestamp = snapshot.fields.get("pair_created_at")
        provider_pair_created_at = None
        raw_created = (
            source_created
            if source_created is not None
            else provider_timestamp.source_timestamp
            if provider_timestamp is not None
            else None
        )
        if raw_created is not None:
            try:
                provider_pair_created_at = to_iso(ensure_utc(parse_iso(raw_created)))
            except ValueError:
                provider_pair_created_at = None
        record["available_timestamps"] = {
            "local_observed_at": to_iso(snapshot.observed_at),
            "local_fetched_at": to_iso(snapshot.fetched_at),
            "first_seen_at": row["first_seen_at"],
            "provider_pair_created_at": provider_pair_created_at,
        }

    for row in assessment_rows:
        chain = str(row["chain"])
        pair_address = str(row["pair_address"])
        pool_id = f"{chain}:{pair_address}"
        record = ensure_pool(
            pool_id,
            pair_address=pair_address,
            token_address=row["token_address"],
            symbol=row["symbol"],
        )
        score = float(row["score"]) if row["score"] is not None else None
        threshold = float(config.paper.min_score)
        reasons = json_loads(row["reasons_json"], [])
        missing = json_loads(row["missing_critical_json"], [])
        decision = decision_by_pool.get(pool_id) or {}
        failure = decision.get("refresh_failure") or refresh_failure_by_pool.get(pool_id)
        record.update(
            {
                "status": "EVALUATED",
                "evaluated": True,
                "risk_label": str(row["label"]),
                "score": score,
                "score_threshold": threshold,
                "threshold": threshold,
                "score_meets_threshold": bool(score >= threshold) if score is not None else None,
                "risk_reason_codes": [str(item) for item in reasons] if isinstance(reasons, list) else [],
                "risk_reasons": [str(item) for item in reasons] if isinstance(reasons, list) else [],
                "missing_critical_fields": [str(item) for item in missing] if isinstance(missing, list) else [],
                "missing_critical": [str(item) for item in missing] if isinstance(missing, list) else [],
                "assessment_id": int(row["id"]),
                "snapshot_id": int(row["snapshot_id"]),
                "assessed_at": str(row["assessed_at"]),
                "data_age_seconds": row["data_age_seconds"],
                "decision_mode": decision.get("decision_mode"),
                "refresh_failure": failure,
            }
        )

    for row in queue_rows:
        chain = str(row["chain"])
        pool_address = str(row["pool_address"])
        pool_id = f"{chain}:{pool_address}"
        snapshot_symbol = None
        snapshot_source = None
        snapshot_observed = None
        snapshot_fetched = None
        try:
            queued_snapshot = TokenSnapshot.model_validate(json_loads(row["snapshot_json"], {}))
            snapshot_symbol = queued_snapshot.symbol
            snapshot_source = queued_snapshot.source
            snapshot_observed = to_iso(queued_snapshot.observed_at)
            snapshot_fetched = to_iso(queued_snapshot.fetched_at)
        except Exception:
            queued_snapshot = None
        record = ensure_pool(
            pool_id,
            pair_address=pool_address,
            token_address=row["token_address"],
            symbol=snapshot_symbol,
            source=snapshot_source,
            synthetic=bool(row["synthetic"]),
            first_seen_at=row["first_seen_at"],
        )
        record["queue_state"] = str(row["status"])
        record["queued_at"] = row["queued_at"]
        record["first_seen_at"] = row["first_seen_at"]
        record["evaluation_count"] = int(row["evaluation_count"])
        if snapshot_observed and snapshot_fetched and not record.get("available_timestamps"):
            record["available_timestamps"] = {
                "local_observed_at": snapshot_observed,
                "local_fetched_at": snapshot_fetched,
                "first_seen_at": row["first_seen_at"],
                "provider_pair_created_at": None,
            }
        if queued_snapshot is not None and not record.get("required_fields"):
            record["required_fields"] = required_fields_for_snapshot(queued_snapshot)
        if str(row["status"]) == "PENDING":
            reason = str(row["last_reason"] or "")
            deferred = deferred_coverage_by_pool.get(pool_id) or {}
            if reason in {"", "AWAITING_EVALUATION"}:
                reason = str(deferred.get("reason") or "QUEUED_DEFERRED")
            record["queue_defer_reason"] = reason
            record["queue_reason"] = reason
            record["defer_reason"] = reason
            if not record["evaluated"]:
                record["status"] = "QUEUED_DEFERRED"
        elif str(row["status"]) == "EXCLUDED" and not record["evaluated"]:
            reason = str(row["last_reason"] or "EXCLUDED")
            record["exclusion_reason"] = reason
            record["status"] = "EXCLUDED"
        elif str(row["status"]) == "EVALUATED" and not record["evaluated"]:
            record["status"] = "QUEUE_EVALUATED_INCOMPLETE"

    for pool_id, item in deferred_coverage_by_pool.items():
        record = ensure_pool(
            pool_id,
            pair_address=str(item.get("pool_id", "")).split(":", 1)[-1],
            first_seen_at=item.get("first_seen_at"),
        )
        reason = str(item.get("reason") or "QUEUED_DEFERRED")
        record["queue_defer_reason"] = record.get("queue_defer_reason") or reason
        record["queue_reason"] = record.get("queue_reason") or reason
        record["defer_reason"] = reason
        if item.get("queued_at") and not record.get("queued_at"):
            record["queued_at"] = item["queued_at"]
        if item.get("evaluation_count") is not None and record.get("evaluation_count") is None:
            record["evaluation_count"] = int(item["evaluation_count"])
        if not record["evaluated"]:
            record["status"] = "QUEUED_DEFERRED"

    for pool_id, reasons in excluded_coverage_reasons.items():
        record = ensure_pool(
            pool_id,
            pair_address=pool_id.split(":", 1)[-1],
        )
        unique_reasons = _unique_strings(reasons)
        record["excluded_occurrences"] = _unique_strings(
            list(record.get("excluded_occurrences") or []) + unique_reasons
        )
        if not record["evaluated"]:
            record["exclusion_reason"] = "; ".join(unique_reasons)
            record["status"] = "EXCLUDED"

    for pool_id in coverage.get("returned_pool_ids") or []:
        if not isinstance(pool_id, str):
            continue
        record = ensure_pool(pool_id, pair_address=pool_id.split(":", 1)[-1])
        if (
            not record["evaluated"]
            and not record.get("defer_reason")
            and not record.get("exclusion_reason")
            and record["status"] == "RECEIVED_UNEVALUATED"
        ):
            record["status"] = "RECEIVED_UNACCOUNTED"
            record["queue_or_exclusion_reason"] = "NO_ASSESSMENT_OR_QUEUE_RECORD"

    def associate_provider_errors(record: dict[str, Any]) -> list[str]:
        matches: list[Any] = []
        pair_address = str(record.get("pool_address") or "")
        token_address = str(record.get("token_address") or "")
        pool_id = str(record.get("pool_id") or "")
        for error in list(scan_meta.get("provider_errors") or []) + scan_error_chunks + outcome_errors:
            text = str(error)
            if (pair_address and pair_address in text) or (
                token_address and token_address in text
            ) or (pool_id and pool_id in text):
                matches.append(text)
        failure = record.get("refresh_failure")
        if failure:
            matches.append(f"POOL_REFRESH_FAILED:{pool_id}:{failure}")
        for excluded_reason in list(record.get("excluded_occurrences") or []):
            if str(excluded_reason).startswith(
                ("POOL_SKIPPED", "DUPLICATE_", "PROVIDER_", "INVALID_", "OHLCV_", "NEW_POOLS_")
            ):
                matches.append(excluded_reason)
        for raw in raw_rows:
            raw_error = raw.get("error")
            if not raw_error:
                continue
            endpoint = str(raw.get("endpoint") or "")
            source_url = str(raw.get("source_url") or "")
            if pair_address and (pair_address in endpoint or pair_address in source_url):
                matches.append(f"raw {raw.get('kind')}:{raw.get('status_code')}:{raw_error}")
        return _unique_strings(matches)

    pools: list[dict[str, Any]] = []
    for record in pools_by_id.values():
        record["provider_errors"] = associate_provider_errors(record)
        if record["evaluated"]:
            record["status"] = "EVALUATED"
        elif record.get("exclusion_reason"):
            record["status"] = "EXCLUDED"
        elif record.get("defer_reason"):
            record["status"] = "QUEUED_DEFERRED"
        elif record.get("queue_state") == "PENDING":
            record["status"] = "QUEUED_DEFERRED"
            reason = "QUEUED_DEFERRED"
            record["defer_reason"] = record["defer_reason"] or reason
            record["queue_defer_reason"] = record["queue_defer_reason"] or reason
            record["queue_reason"] = record["queue_reason"] or reason
        record["queue_reason"] = record.get("queue_reason") or record.get("queue_defer_reason")
        record["queue_or_exclusion_reason"] = (
            record.get("exclusion_reason")
            or record.get("defer_reason")
            or record.get("queue_or_exclusion_reason")
        )
        record["reason"] = record["queue_or_exclusion_reason"]
        record["queue_or_exclusion_reasons"] = _unique_strings(
            list(record.get("excluded_occurrences") or [])
            + ([record["queue_or_exclusion_reason"]] if record["queue_or_exclusion_reason"] else [])
        )
        record.pop("_current_snapshot", None)
        pools.append(record)

    raw_statuses = [
        {
            "kind": row.get("kind"),
            "endpoint": row.get("endpoint"),
            "fetched_at": row.get("fetched_at"),
            "status_code": row.get("status_code"),
            "sha256": row.get("sha256"),
            "error": row.get("error"),
        }
        for row in raw_rows
    ]
    latest_raw_at = max(
        (str(row.get("fetched_at")) for row in raw_rows if row.get("fetched_at")),
        default=None,
    )
    provider_errors = _unique_strings(provider_errors)
    provider_reached = bool(raw_rows)
    retrieved_at = (
        str(scan_row["finished_at"] or scan_row["started_at"])
        if scan_row is not None
        else (outcome.finished_at or to_iso(now))
    )
    latest_scan = scan_row
    assessment_counts: dict[str, int] = {
        "PAPER_BUY_CANDIDATE": 0,
        "HOLD_INSUFFICIENT_DATA": 0,
        "REJECT": 0,
    }
    for row in assessment_rows:
        label = str(row.get("label"))
        if label in assessment_counts:
            assessment_counts[label] += 1
    evaluated_pool_count = sum(1 for record in pools if record["evaluated"])
    queued_deferred_count_records = sum(
        1 for record in pools if record["status"] == "QUEUED_DEFERRED"
    )
    excluded_count_records = sum(1 for record in pools if record["status"] == "EXCLUDED")
    coverage_evaluated = (
        int(coverage["evaluated"]) if isinstance(coverage.get("evaluated"), int) else evaluated_pool_count
    )
    coverage_queued = (
        int(coverage["queued"]) if isinstance(coverage.get("queued"), int) else queued_deferred_count_records
    )
    coverage_excluded = (
        int(coverage["excluded"]) if isinstance(coverage.get("excluded"), int) else excluded_count_records
    )
    paper_orders_count = len(order_rows)
    paper_positions_count = len(position_rows)
    total_orders_row = db.fetchone("SELECT COUNT(*) AS c FROM orders")
    total_positions_row = db.fetchone("SELECT COUNT(*) AS c FROM positions")
    total_orders_count = int(total_orders_row["c"]) if total_orders_row is not None else paper_orders_count
    total_positions_count = (
        int(total_positions_row["c"]) if total_positions_row is not None else paper_positions_count
    )

    def _nonnegative_int(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    market_page_requests = _nonnegative_int(coverage.get("market_page_requests"))
    authority_lookup_requests = _nonnegative_int(coverage.get("authority_lookup_requests"))
    if authority_lookup_requests == 0:
        authority_lookup_requests = _nonnegative_int(coverage.get("authority_rpc_lookups"))
    authority_lookup_pool_count = _nonnegative_int(coverage.get("authority_lookup_pool_count"))
    authority_rpc_enabled = bool(
        config.mint_authority_rpc.enabled and config.mint_authority_rpc.url
    )
    counts = {
        "evaluations": len(assessment_rows),
        "evaluated_pools": evaluated_pool_count,
        "queued_deferred_pools": queued_deferred_count_records,
        "queued_pools": queued_deferred_count_records,
        "deferred_pools": queued_deferred_count_records,
        "excluded_pools": excluded_count_records,
        "coverage_evaluated": coverage_evaluated,
        "coverage_queued": coverage_queued,
        "coverage_excluded": coverage_excluded,
        "paper_orders": paper_orders_count,
        "paper_positions": paper_positions_count,
        "paper_open_positions": open_position_count,
        "market_page_requests": market_page_requests,
        "authority_lookup_requests": authority_lookup_requests,
        "authority_rpc_lookups": authority_lookup_requests,
    }
    return {
        "status": outcome.status,
        "scope": "BOUNDED_ONE_SHOT_READ_ONLY_SMOKE_TEST",
        "paper_trading_only": True,
        "data_label": data_label,
        "synthetic": bool(outcome.synthetic),
        "provider": outcome.provider,
        "chain": "solana",
        "retrieved_at": retrieved_at,
        "scan_id": outcome.scan_id,
        "provider_reached": provider_reached,
        "provider_reported_pool_count": _raw_pool_count(raw_rows),
        "returned_pool_count": len(snapshots_rows),
        "recorded_pool_count": len(snapshots_rows),
        "received_pool_count": (
            int(coverage["returned"]) if isinstance(coverage.get("returned"), int) else len(snapshots_rows)
        ),
        "evaluated_pool_count": evaluated_pool_count,
        "queued_deferred_pool_count": queued_deferred_count_records,
        "excluded_pool_count": excluded_count_records,
        "pool_ids": [pool["pool_id"] for pool in pools],
        "pools": pools,
        "required_fields": list(REQUIRED_SMOKE_FIELDS),
        "pools_with_all_required_fields_fresh": sum(
            1
            for pool in pools
            if isinstance(pool.get("required_fields"), dict)
            and pool["required_fields"]
            and all(item.get("fresh") for item in pool["required_fields"].values())
        ),
        "available_data_timestamps": {
            "local_observed_at": latest_scan["started_at"] if latest_scan is not None else None,
            "raw_fetched_at": latest_raw_at,
            "provider_pair_created_at": [
                pool.get("available_timestamps", {}).get("provider_pair_created_at")
                for pool in pools
                if pool.get("available_timestamps", {}).get("provider_pair_created_at") is not None
            ],
        },
        "raw_response_count": len(raw_rows),
        "raw_responses": raw_statuses,
        "market_page_requests": market_page_requests,
        "authority_lookup_requests": authority_lookup_requests,
        "authority_rpc_lookups": authority_lookup_requests,
        "authority_lookup_pool_count": authority_lookup_pool_count,
        "authority_rpc_enabled": authority_rpc_enabled,
        "errors": outcome_errors,
        "provider_errors": provider_errors,
        "risk_assessment_counts": assessment_counts,
        "evaluations_count": len(assessment_rows),
        "evaluation_count": len(assessment_rows),
        "queued_deferred_count": coverage_queued,
        "deferred_count": coverage_queued,
        "excluded_count": coverage_excluded,
        "paper_orders_count": paper_orders_count,
        "paper_positions_count": paper_positions_count,
        "paper_open_positions_count": open_position_count,
        "counts": counts,
        "evaluations": len(assessment_rows),
        "queued_deferred": coverage_queued,
        "excluded": coverage_excluded,
        "paper_orders": paper_orders_count,
        "paper_positions": paper_positions_count,
        "paper_orders_total_count": total_orders_count,
        "paper_positions_total_count": total_positions_count,
        "paper_workflow": {
            "paper_only": True,
            "assessments_recorded": len(assessment_rows),
            "paper_results_count": len(outcome.paper_results or []),
            "orders_recorded": paper_orders_count,
            "positions_recorded": paper_positions_count,
            "open_positions": open_position_count,
            "paper_orders_count": paper_orders_count,
            "paper_positions_count": paper_positions_count,
            "reconciliation_ok": bool(paper.reconcile().get("ok")),
        },
        "request_budget": {
            "planned_requests_per_scan": int(getattr(provider, "planned_requests", 1) or 1),
            "max_requests_per_minute": int(
                getattr(provider, "max_requests_per_minute", config.app.max_requests_per_minute)
            ),
            "max_retries_in_smoke_mode": 0,
            "ohlcv_pools_per_scan_in_smoke_mode": 0,
            "pending_pool_refresh_in_smoke_mode": False,
            "market_page_requests": market_page_requests,
            "authority_lookup_requests": authority_lookup_requests,
            "authority_rpc_lookups": authority_lookup_requests,
            "authority_lookup_pool_count": authority_lookup_pool_count,
            "authority_rpc_enabled": authority_rpc_enabled,
            "page": 1,
        },
        "coverage_note": SMOKE_COVERAGE_SYNTHETIC if outcome.synthetic else SMOKE_COVERAGE_LIVE,
        "scan_coverage": coverage,
    }


async def run_smoke(
    config: Config,
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    provider: MarketDataProvider | None = None,
    transport: Any | None = None,
    mint_account_source: Any | None = None,
) -> dict[str, Any]:
    """Run exactly one bounded read-only scan and return a compact audited summary."""

    if provider is None:
        effective_config = build_one_shot_config(config)
        provider = GeckoTerminalReadOnlyProvider(
            effective_config.geckoterminal, transport=transport
        )
    elif isinstance(provider, GeckoTerminalReadOnlyProvider):
        effective_config = config.model_copy(deep=True)
        one_shot_gecko = provider.config.model_copy(
            update={"enabled": True, "max_retries": 0, "ohlcv_pools_per_scan": 0}
        )
        provider = GeckoTerminalReadOnlyProvider(
            one_shot_gecko,
            transport=provider._transport,
            sleep_fn=provider._sleep_fn,
        )
        effective_config.geckoterminal = one_shot_gecko
    else:
        effective_config = config.model_copy(deep=True)
    rpc_transport = transport
    if rpc_transport is None:
        rpc_transport = getattr(provider, "_transport", None)
    scanner_mint_source = mint_account_source
    if (
        scanner_mint_source is None
        and rpc_transport is not None
        and effective_config.mint_authority_rpc.enabled
        and effective_config.mint_authority_rpc.url
    ):
        scanner_mint_source = SolanaRpcGetAccountInfoSource(
            effective_config.mint_authority_rpc.url,
            timeout_seconds=effective_config.mint_authority_rpc.timeout_seconds,
            transport=rpc_transport,
        )
    path = db_path or str(resolve_database_path(DEFAULT_SMOKE_DB))
    db = Database(path)
    scan_time = ensure_utc(now or utcnow())
    risk = RiskEngine(effective_config)
    paper = PaperEngine(db, effective_config)
    paper.ensure_portfolio(scan_time)
    scanner = Scanner(
        db=db,
        config=effective_config,
        provider=provider,
        risk=risk,
        paper=paper,
        mint_account_source=scanner_mint_source,
        smoke_mode=True,
    )
    outcome = await scanner.run_scan(trigger="smoke", now=scan_time)
    return build_smoke_summary(
        db=db,
        config=effective_config,
        provider=provider,
        outcome=outcome,
        now=scan_time,
        paper=paper,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bounded one-shot read-only GeckoTerminal smoke test (PAPER ONLY, keyless)"
    )
    parser.add_argument("--db", default=None, help="SQLite path for the smoke audit trail")
    parser.add_argument("--fixture", action="store_true", help="Use SYNTHETIC_FIXTURE demo data instead of live network")
    args = parser.parse_args(argv)
    try:
        config = load_config()
        db_path = args.db or str(resolve_database_path(DEFAULT_SMOKE_DB))
        if args.fixture:
            summary = asyncio.run(
                run_smoke(config, db_path=db_path, provider=DemoProvider())
            )
        else:
            summary = asyncio.run(run_smoke(config, db_path=db_path))
    except Exception as exc:  # concise redacted failure, never echo URLs or credentials
        payload = {
            "status": "FAILED",
            "scope": "BOUNDED_ONE_SHOT_READ_ONLY_SMOKE_TEST",
            "paper_trading_only": True,
            "data_label": None,
            "provider": "geckoterminal_keyless",
            "chain": "solana",
            "retrieved_at": to_iso(utcnow()),
            "errors": [redact_error(f"{type(exc).__name__}: {exc}")],
        }
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return 1
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    ok = bool(
        summary.get("status") == "COMPLETED"
        and not summary.get("errors")
        and summary.get("returned_pool_count", 0) > 0
        and summary.get("data_label") in {"LIVE_PROVIDER_DATA", "SYNTHETIC_FIXTURE"}
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
