from __future__ import annotations

import asyncio
import csv
import io
from datetime import timedelta
from typing import Any

from memescope.backtest import BacktestEngine
from memescope.config import Config
from memescope.db import Database, json_dumps, json_loads
from memescope.metrics import compute_metrics
from memescope.models import TokenSnapshot, parse_iso, to_iso, utcnow
from memescope.paper import PaperEngine
from memescope.providers.base import MarketDataProvider
from memescope.providers.demo_history import build_demo_history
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
        interval = max(5, int(self.config.app.scan_interval_seconds))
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

    def _latest_fresh_price(self, position: dict[str, Any] | None, now) -> float | None:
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
        usable, _ = snapshot.field_is_usable("price_usd", now, self.config.app.stale_after_seconds)
        if not usable:
            return None
        try:
            value = float(snapshot.fields["price_usd"].value)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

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
            latest_price = self._latest_fresh_price(position_view["position"], now)
            position_view = self.paper.open_position_view(now, latest_price=latest_price)
        trades = [dict(row) for row in self.db.fetchall(
            "SELECT * FROM trades WHERE status = 'CLOSED' ORDER BY id ASC LIMIT 5000"
        )]
        metrics = compute_metrics(
            trades,
            starting_balance_usd=float(
                portfolio["starting_balance_usd"]
                if portfolio
                else self.config.paper.starting_balance_usd
            ),
            open_unrealized_pnl_usd=(
                position_view["unrealized_pnl_usd"] if position_view else None
            ),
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

        return {
            "paper_trading_only": True,
            "synthetic": bool(self.provider.synthetic),
            "demo_mode_label": self.config.app.demo_mode_label if self.provider.synthetic else None,
            "data_mode": self.config.data_mode,
            "provider": {
                "name": self.provider.name,
                "synthetic": bool(self.provider.synthetic),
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
            "last_scan": last_scan,
            "provider_freshness": self.provider_freshness(),
            "recent_errors": recent_errors[:8],
            "reconciliation": self.paper.reconcile(),
            "scan_interval_seconds": self.config.app.scan_interval_seconds,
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

    def provider_freshness(self) -> dict[str, Any]:
        now = utcnow()
        latest_row = self.db.fetchone("SELECT MAX(fetched_at) AS latest FROM snapshots")
        latest = latest_row["latest"] if latest_row else None
        age_seconds: int | None = None
        if latest:
            try:
                age_seconds = max(0, int((now - parse_iso(latest)).total_seconds()))
            except ValueError:
                age_seconds = None
        window_start = to_iso(now - timedelta(seconds=60))
        requests_row = self.db.fetchone(
            "SELECT COUNT(*) AS c FROM provider_requests WHERE requested_at > ?",
            (window_start,),
        )
        max_requests = (
            int(self.config.app.max_requests_per_minute)
            if self.provider.synthetic
            else min(
                int(self.config.app.max_requests_per_minute),
                int(self.config.dexscreener.max_requests_per_minute),
            )
        )
        return {
            "provider": self.provider.name,
            "synthetic": bool(self.provider.synthetic),
            "latest_snapshot_at": latest,
            "age_seconds": age_seconds,
            "is_stale": latest is None or age_seconds is None or age_seconds > self.config.app.stale_after_seconds,
            "stale_after_seconds": self.config.app.stale_after_seconds,
            "max_requests_per_minute": max_requests,
            "scan_interval_seconds": self.config.app.scan_interval_seconds,
        }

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

    def assessments_for_pair(self, pair_address: str) -> list[dict[str, Any]]:
        rows = self.db.fetchall(
            "SELECT * FROM assessments WHERE pair_address = ? ORDER BY id DESC LIMIT 50",
            (pair_address,),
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

    def run_backtest(self) -> dict[str, Any]:
        report = self.backtester.run(build_demo_history(bars=120))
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
