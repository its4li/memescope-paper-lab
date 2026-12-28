from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scan_leases (
            name TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS provider_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL,
            requested_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_provider_requests_time
            ON provider_requests(provider, requested_at);

        CREATE TABLE IF NOT EXISTS scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            trigger_type TEXT NOT NULL,
            provider TEXT NOT NULL,
            mode TEXT NOT NULL,
            status TEXT NOT NULL,
            synthetic INTEGER NOT NULL DEFAULT 0,
            tokens_seen INTEGER NOT NULL DEFAULT 0,
            passed INTEGER NOT NULL DEFAULT 0,
            held INTEGER NOT NULL DEFAULT 0,
            rejected INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            meta_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
            chain TEXT NOT NULL,
            token_address TEXT NOT NULL,
            pair_address TEXT NOT NULL,
            symbol TEXT NOT NULL,
            name TEXT NOT NULL,
            source TEXT NOT NULL,
            synthetic INTEGER NOT NULL DEFAULT 0,
            observed_at TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            UNIQUE(scan_id, chain, pair_address)
        );
        CREATE INDEX IF NOT EXISTS idx_snapshots_token_time
            ON snapshots(chain, token_address, observed_at DESC);

        CREATE TABLE IF NOT EXISTS assessments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
            scan_id INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
            chain TEXT NOT NULL,
            token_address TEXT NOT NULL,
            pair_address TEXT NOT NULL,
            symbol TEXT NOT NULL,
            assessed_at TEXT NOT NULL,
            score REAL NOT NULL,
            label TEXT NOT NULL,
            synthetic INTEGER NOT NULL DEFAULT 0,
            rule_version TEXT NOT NULL,
            data_age_seconds INTEGER,
            reasons_json TEXT NOT NULL,
            breakdown_json TEXT NOT NULL,
            missing_critical_json TEXT NOT NULL,
            UNIQUE(snapshot_id)
        );
        CREATE INDEX IF NOT EXISTS idx_assessments_token_time
            ON assessments(chain, token_address, assessed_at DESC);

        CREATE TABLE IF NOT EXISTS portfolios (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            starting_balance_usd REAL NOT NULL,
            cash_balance_usd REAL NOT NULL,
            realized_pnl_usd REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mode TEXT NOT NULL DEFAULT 'FORWARD_PAPER',
            chain TEXT NOT NULL,
            token_address TEXT NOT NULL,
            pair_address TEXT NOT NULL,
            symbol TEXT NOT NULL,
            status TEXT NOT NULL,
            opened_at TEXT NOT NULL,
            closed_at TEXT,
            quantity REAL NOT NULL,
            entry_quote_price_usd REAL NOT NULL,
            entry_fill_price_usd REAL NOT NULL,
            exit_quote_price_usd REAL,
            exit_fill_price_usd REAL,
            entry_notional_usd REAL NOT NULL,
            exit_gross_usd REAL,
            entry_fee_usd REAL NOT NULL,
            exit_fee_usd REAL NOT NULL DEFAULT 0,
            entry_slippage_usd REAL NOT NULL,
            exit_slippage_usd REAL NOT NULL DEFAULT 0,
            total_costs_usd REAL NOT NULL,
            realized_pnl_usd REAL NOT NULL DEFAULT 0,
            pnl_before_costs_usd REAL NOT NULL DEFAULT 0,
            exit_reason TEXT,
            entry_reason TEXT NOT NULL,
            entry_assessment_id INTEGER,
            exit_assessment_id INTEGER,
            synthetic INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id INTEGER REFERENCES trades(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            chain TEXT NOT NULL,
            token_address TEXT NOT NULL,
            pair_address TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
            status TEXT NOT NULL CHECK (status IN ('FILLED', 'PARTIAL', 'REJECTED', 'BLOCKED')),
            reason TEXT NOT NULL,
            requested_notional_usd REAL,
            requested_quantity REAL,
            quote_price_usd REAL,
            effective_price_usd REAL,
            filled_quantity REAL NOT NULL DEFAULT 0,
            filled_notional_usd REAL NOT NULL DEFAULT 0,
            fee_usd REAL NOT NULL DEFAULT 0,
            slippage_usd REAL NOT NULL DEFAULT 0,
            fill_ratio REAL NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            is_synthetic INTEGER NOT NULL DEFAULT 0,
            snapshot_id INTEGER,
            quote_observed_at TEXT,
            details_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_orders_time ON orders(created_at DESC);

        CREATE TABLE IF NOT EXISTS ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            entry_type TEXT NOT NULL,
            order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL,
            trade_id INTEGER REFERENCES trades(id) ON DELETE SET NULL,
            cash_delta_usd REAL NOT NULL,
            balance_after_usd REAL NOT NULL,
            memo TEXT NOT NULL,
            synthetic INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_ledger_time ON ledger(created_at, id);

        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id INTEGER NOT NULL UNIQUE REFERENCES trades(id) ON DELETE CASCADE,
            chain TEXT NOT NULL,
            token_address TEXT NOT NULL,
            pair_address TEXT NOT NULL,
            symbol TEXT NOT NULL,
            quantity REAL NOT NULL,
            cost_basis_usd REAL NOT NULL,
            entry_quote_price_usd REAL NOT NULL,
            entry_fill_price_usd REAL NOT NULL,
            opened_at TEXT NOT NULL,
            stop_loss_price_usd REAL NOT NULL,
            take_profit_price_usd REAL,
            status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED')),
            synthetic INTEGER NOT NULL DEFAULT 0,
            entry_snapshot_id INTEGER,
            entry_assessment_id INTEGER,
            closed_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_position
            ON positions(status) WHERE status = 'OPEN';

        CREATE TABLE IF NOT EXISTS backtest_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            mode TEXT NOT NULL,
            data_source TEXT NOT NULL,
            synthetic INTEGER NOT NULL,
            reconciled INTEGER NOT NULL,
            params_json TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            ledger_json TEXT NOT NULL,
            trades_json TEXT NOT NULL,
            orders_json TEXT NOT NULL DEFAULT '[]',
            decisions_json TEXT NOT NULL DEFAULT '[]',
            coverage_json TEXT NOT NULL DEFAULT '{}',
            assumptions_json TEXT NOT NULL DEFAULT '[]',
            note TEXT NOT NULL
        );
        """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS equity_marks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            marked_at TEXT NOT NULL,
            mark_key TEXT NOT NULL,
            cash_balance_usd REAL NOT NULL,
            net_liquidation_value_usd REAL NOT NULL,
            estimated_exit_costs_usd REAL NOT NULL,
            equity_usd REAL NOT NULL,
            synthetic INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_equity_marks_time ON equity_marks(marked_at, id);
        """,
    ),
    (
        3,
        """
        CREATE TABLE IF NOT EXISTS provider_raw_responses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id INTEGER REFERENCES scans(id) ON DELETE SET NULL,
            provider TEXT NOT NULL,
            kind TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            params_json TEXT NOT NULL DEFAULT '{}',
            query TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            fetched_at TEXT NOT NULL,
            status_code INTEGER,
            sha256 TEXT NOT NULL,
            body_text TEXT NOT NULL,
            content_type TEXT NOT NULL DEFAULT '',
            synthetic INTEGER NOT NULL DEFAULT 0,
            error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_raw_responses_scan ON provider_raw_responses(scan_id);
        CREATE INDEX IF NOT EXISTS idx_raw_responses_time ON provider_raw_responses(fetched_at, id);

        CREATE TABLE IF NOT EXISTS pool_discovery (
            chain TEXT NOT NULL,
            pool_address TEXT NOT NULL,
            token_address TEXT NOT NULL,
            quote_token_address TEXT,
            symbol TEXT NOT NULL,
            name TEXT NOT NULL,
            first_provider TEXT NOT NULL,
            last_provider TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            first_scan_id INTEGER,
            last_scan_id INTEGER,
            source_created_at TEXT,
            synthetic INTEGER NOT NULL DEFAULT 0,
            provenance_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (chain, pool_address)
        );
        CREATE INDEX IF NOT EXISTS idx_pool_discovery_first_seen ON pool_discovery(first_seen_at);

        CREATE TABLE IF NOT EXISTS ohlcv_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id INTEGER REFERENCES scans(id) ON DELETE SET NULL,
            raw_response_id INTEGER REFERENCES provider_raw_responses(id) ON DELETE SET NULL,
            provider TEXT NOT NULL,
            chain TEXT NOT NULL,
            pool_address TEXT NOT NULL,
            token_address TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            aggregate INTEGER NOT NULL,
            candle_at TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            currency TEXT NOT NULL,
            token_side TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            synthetic INTEGER NOT NULL DEFAULT 0,
            UNIQUE(raw_response_id, candle_at)
        );
        CREATE INDEX IF NOT EXISTS idx_ohlcv_pool_time
            ON ohlcv_candles(chain, pool_address, timeframe, aggregate, candle_at);
        CREATE INDEX IF NOT EXISTS idx_ohlcv_observed ON ohlcv_candles(observed_at, id);

        CREATE TABLE IF NOT EXISTS evaluation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_at TEXT NOT NULL,
            data_source TEXT NOT NULL,
            synthetic INTEGER NOT NULL DEFAULT 0,
            mixed_sources INTEGER NOT NULL DEFAULT 0,
            rules_hash TEXT NOT NULL,
            report_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_evaluation_runs_time ON evaluation_runs(run_at DESC, id DESC);
        """,
    ),
    (
        4,
        """
        CREATE TABLE IF NOT EXISTS pool_evaluation_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL,
            chain TEXT NOT NULL,
            pool_address TEXT NOT NULL,
            token_address TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            observed_at TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            source_created_at TEXT,
            queued_at TEXT NOT NULL,
            queued_scan_id INTEGER REFERENCES scans(id) ON DELETE SET NULL,
            last_reason TEXT NOT NULL DEFAULT '',
            synthetic INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDING'
                CHECK (status IN ('PENDING', 'EVALUATED', 'EXCLUDED')),
            evaluated_scan_id INTEGER REFERENCES scans(id) ON DELETE SET NULL,
            evaluated_at TEXT,
            evaluation_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE(provider, chain, pool_address)
        );
        CREATE INDEX IF NOT EXISTS idx_pool_eval_queue_pending
            ON pool_evaluation_queue(provider, synthetic, status, evaluation_count, queued_at, id);
        CREATE INDEX IF NOT EXISTS idx_pool_eval_queue_pool
            ON pool_evaluation_queue(chain, pool_address);
        """,
    ),
    (
        5,
        """
        ALTER TABLE orders ADD COLUMN signal_key TEXT;
        ALTER TABLE orders ADD COLUMN execution_label TEXT NOT NULL DEFAULT 'SIMULATED_PAPER';
        ALTER TABLE orders ADD COLUMN fill_result TEXT NOT NULL DEFAULT 'UNKNOWN';
        ALTER TABLE orders ADD COLUMN quote_source TEXT;
        ALTER TABLE orders ADD COLUMN quote_status TEXT;
        UPDATE orders SET fill_result = CASE
            WHEN status IN ('FILLED', 'PARTIAL') THEN 'FILLED'
            WHEN status = 'BLOCKED' THEN 'UNFILLED'
            ELSE 'REJECTED'
        END
        WHERE fill_result = 'UNKNOWN';
        CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_signal_key
            ON orders(signal_key) WHERE signal_key IS NOT NULL;
        ALTER TABLE trades ADD COLUMN execution_label TEXT NOT NULL DEFAULT 'SIMULATED_PAPER';
        ALTER TABLE positions ADD COLUMN execution_label TEXT NOT NULL DEFAULT 'SIMULATED_PAPER';
        ALTER TABLE ledger ADD COLUMN execution_label TEXT NOT NULL DEFAULT 'SIMULATED_PAPER';
        ALTER TABLE equity_marks ADD COLUMN execution_label TEXT NOT NULL DEFAULT 'SIMULATED_PAPER';
        """,
    ),
]


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def json_loads(value: str | None, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    return json.loads(value)


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._memory_connection: sqlite3.Connection | None = None
        if self.path != ":memory:":
            Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        else:
            self._memory_connection = self._new_connection()
        self.migrate()

    def _new_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=15.0, isolation_level=None, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def connect(self) -> sqlite3.Connection:
        if self._memory_connection is not None:
            return self._memory_connection
        return self._new_connection()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        finally:
            if self._memory_connection is None:
                connection.close()

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        finally:
            if self._memory_connection is None:
                connection.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self.transaction() as connection:
            cursor = connection.execute(sql, params)
            return int(cursor.lastrowid or 0)

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self.connection() as connection:
            return list(connection.execute(sql, params).fetchall())

    def migrate(self) -> None:
        if self.path != ":memory:":
            with self.connection() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
        with self.connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                row["version"]
                for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for version, script in MIGRATIONS:
                if version in applied:
                    continue
                connection.executescript(script)
                connection.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                    (version,),
                )
