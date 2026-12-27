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
    """One new_pools GET only: no retries, no OHLCV call, no pagination loop."""

    smoke = config.model_copy(deep=True)
    one_shot = config.geckoterminal.model_copy(
        update={"enabled": True, "max_retries": 0, "ohlcv_pools_per_scan": 0}
    )
    smoke.data_mode = "geckoterminal"
    smoke.geckoterminal = one_shot
    smoke.app.max_tokens_per_scan = max(
        int(smoke.app.max_tokens_per_scan), int(one_shot.max_pools_per_page)
    )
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
    raw_rows: list[dict[str, Any]] = []
    snapshots_rows: list[Any] = []
    assessments_by_pair: dict[str, Any] = {}
    if outcome.scan_id is not None:
        raw_rows = [
            dict(row)
            for row in db.fetchall(
                """
                SELECT kind, endpoint, fetched_at, status_code, sha256, body_text, error, synthetic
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
        for row in db.fetchall(
            """
            SELECT pair_address, label, missing_critical_json, reasons_json
            FROM assessments WHERE scan_id = ? ORDER BY id ASC
            """,
            (outcome.scan_id,),
        ):
            assessments_by_pair[str(row["pair_address"])] = row

    pools: list[dict[str, Any]] = []
    for row in snapshots_rows:
        try:
            snapshot = TokenSnapshot.model_validate(json_loads(row["payload_json"], {}))
        except Exception:
            same = row["pair_address"]
            pools.append(
                {
                    "pool_id": f"{row['chain']}:{same}",
                    "pool_address": same,
                    "token_address": row["token_address"],
                    "symbol": row["symbol"],
                    "parse_error": "STORED_SNAPSHOT_INVALID",
                }
            )
            continue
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
        assessment = assessments_by_pair.get(snapshot.pair_address)
        missing_critical: list[str] = []
        risk_label = None
        if assessment is not None:
            risk_label = str(assessment["label"])
            missing_critical = [
                str(item) for item in json_loads(assessment["missing_critical_json"], [])
            ]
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
        pools.append(
            {
                "pool_id": snapshot.pair_key,
                "pool_address": snapshot.pair_address,
                "token_address": snapshot.token_address,
                "symbol": snapshot.symbol,
                "source": snapshot.source,
                "synthetic": bool(snapshot.synthetic),
                "available_timestamps": {
                    "local_observed_at": to_iso(snapshot.observed_at),
                    "local_fetched_at": to_iso(snapshot.fetched_at),
                    "first_seen_at": row["first_seen_at"],
                    "provider_pair_created_at": provider_pair_created_at,
                },
                "required_fields": required_fields,
                "risk_label": risk_label,
                "missing_critical_fields": missing_critical,
            }
        )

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
    errors = [redact_error(item) for item in (outcome.errors or [])]
    provider_reached = bool(raw_rows)
    retrieved_at = (
        str(scan_row["finished_at"] or scan_row["started_at"])
        if scan_row is not None
        else (outcome.finished_at or to_iso(now))
    )
    latest_scan = scan_row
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
        "returned_pool_count": len(pools),
        "recorded_pool_count": len(pools),
        "pool_ids": [pool["pool_id"] for pool in pools],
        "pools": pools,
        "required_fields": list(REQUIRED_SMOKE_FIELDS),
        "pools_with_all_required_fields_fresh": sum(
            1
            for pool in pools
            if isinstance(pool.get("required_fields"), dict)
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
        "errors": errors,
        "risk_assessment_counts": {
            "PAPER_BUY_CANDIDATE": int(outcome.passed),
            "HOLD_INSUFFICIENT_DATA": int(outcome.held),
            "REJECT": int(outcome.rejected),
        },
        "paper_workflow": {
            "paper_only": True,
            "assessments_recorded": len(assessments_by_pair),
            "paper_results_count": len(outcome.paper_results or []),
            "reconciliation_ok": bool(paper.reconcile().get("ok")),
        },
        "request_budget": {
            "planned_requests_per_scan": int(getattr(provider, "planned_requests", 1) or 1),
            "max_requests_per_minute": int(
                getattr(provider, "max_requests_per_minute", config.app.max_requests_per_minute)
            ),
            "max_retries_in_smoke_mode": 0,
            "ohlcv_pools_per_scan_in_smoke_mode": 0,
            "page": 1,
        },
        "coverage_note": SMOKE_COVERAGE_SYNTHETIC if outcome.synthetic else SMOKE_COVERAGE_LIVE,
        "scan_coverage": outcome.coverage if isinstance(getattr(outcome, "coverage", None), dict) else {},
    }


async def run_smoke(
    config: Config,
    *,
    db_path: str | None = None,
    now: datetime | None = None,
    provider: MarketDataProvider | None = None,
    transport: Any | None = None,
) -> dict[str, Any]:
    """Run exactly one bounded read-only scan and return a compact audited summary."""

    if provider is None:
        effective_config = build_one_shot_config(config)
        provider = GeckoTerminalReadOnlyProvider(
            effective_config.geckoterminal, transport=transport
        )
    else:
        effective_config = config.model_copy(deep=True)
        effective_config.app.max_tokens_per_scan = max(
            int(effective_config.app.max_tokens_per_scan), 20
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
