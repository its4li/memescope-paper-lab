from __future__ import annotations

import sqlite3

from memescope.db import MIGRATIONS, Database

LEGACY_TABLES = {
    "provider_raw_responses",
    "pool_discovery",
    "ohlcv_candles",
    "evaluation_runs",
    "pool_evaluation_queue",
}


def _versions(db: Database) -> list[int]:
    return [int(row["version"]) for row in db.fetchall("SELECT version FROM schema_migrations ORDER BY version")]


def test_fresh_database_applies_all_migrations_and_new_tables():
    db = Database(":memory:")
    assert [version for version, _ in MIGRATIONS] == [1, 2, 3, 4, 5]
    assert _versions(db) == [1, 2, 3, 4, 5]
    tables = {
        row["name"]
        for row in db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert LEGACY_TABLES <= tables
    assert {"snapshots", "assessments", "portfolios", "trades", "orders", "ledger", "equity_marks"} <= tables


def test_migration_3_is_additive_and_preserves_existing_data(tmp_path):
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for version, script in MIGRATIONS[:2]:
        connection.executescript(script)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, '2026-01-01T00:00:00.000Z')",
            (version,),
        )
    connection.execute(
        "INSERT INTO portfolios(id, starting_balance_usd, cash_balance_usd, realized_pnl_usd, updated_at) "
        "VALUES (1, 30.0, 30.0, 0.0, '2026-01-01T00:00:00.000Z')"
    )
    connection.execute(
        "INSERT INTO ledger(created_at, entry_type, cash_delta_usd, balance_after_usd, memo, synthetic) "
        "VALUES ('2026-01-01T00:00:00.000Z', 'OPENING_BALANCE', 30.0, 30.0, 'legacy', 0)"
    )
    connection.commit()
    connection.close()

    db = Database(path)
    assert _versions(db) == [1, 2, 3, 4, 5]
    portfolio = db.fetchone("SELECT * FROM portfolios WHERE id = 1")
    assert portfolio["starting_balance_usd"] == 30.0
    ledger = db.fetchone("SELECT * FROM ledger WHERE entry_type = 'OPENING_BALANCE'")
    assert ledger["memo"] == "legacy"
    assert ledger["cash_delta_usd"] == 30.0

    # Reopening an already-migrated database is idempotent and preserves migration 3 data.
    db.execute(
        "INSERT INTO pool_discovery(chain, pool_address, token_address, symbol, name, first_provider, "
        "last_provider, first_seen_at, last_seen_at, synthetic, provenance_json) "
        "VALUES ('solana', 'pool1', 'token1', 'SYN', 'Synthetic', 'fixture', 'fixture', "
        "'2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z', 1, '{}')"
    )
    reopened = Database(path)
    assert _versions(reopened) == [1, 2, 3, 4, 5]
    assert reopened.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 1


def test_migration_rollback_is_documented_as_restore_backup_or_drop_new_tables(tmp_path):
    """Migration 3 adds only new tables, so rollback does not need to rewrite prior rows."""

    path = tmp_path / "rollback.db"
    db = Database(path)
    db.execute(
        "INSERT INTO provider_raw_responses(provider, kind, endpoint, fetched_at, sha256, body_text) "
        "VALUES ('fixture', 'new_pools', '/x', '2026-01-01T00:00:00.000Z', 'hash', '{}')"
    )
    # Simulate the documented rollback path for migration 3: drop its new tables and remove its marker.
    with db.transaction(immediate=True) as conn:
        for table in ("evaluation_runs", "ohlcv_candles", "pool_discovery", "provider_raw_responses"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("DELETE FROM schema_migrations WHERE version = 3")
    assert _versions(db) == [1, 2, 4, 5]
    # Re-applying migration 3 works on the rolled-back database while migration 4/5 remain.
    db.migrate()
    assert _versions(db) == [1, 2, 3, 4, 5]
    assert db.fetchone("SELECT COUNT(*) AS c FROM provider_raw_responses")["c"] == 0


def test_migration_4_queue_table_is_additive_and_rollback_safe(tmp_path):
    path = tmp_path / "queue_rollback.db"
    db = Database(path)
    db.execute(
        "INSERT INTO pool_discovery(chain, pool_address, token_address, symbol, name, first_provider, "
        "last_provider, first_seen_at, last_seen_at, synthetic, provenance_json) "
        "VALUES ('solana', 'pool1', 'token1', 'SYN', 'Synthetic', 'fixture', 'fixture', "
        "'2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z', 1, '{}')"
    )
    db.execute(
        "INSERT INTO pool_evaluation_queue(provider, chain, pool_address, token_address, snapshot_json, "
        "observed_at, fetched_at, first_seen_at, queued_at, synthetic) "
        "VALUES ('fixture', 'solana', 'pool1', 'token1', '{}', '2026-01-01T00:00:00.000Z', "
        "'2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z', 1)"
    )
    with db.transaction(immediate=True) as conn:
        conn.execute("DROP TABLE pool_evaluation_queue")
        conn.execute("DELETE FROM schema_migrations WHERE version = 4")
    assert _versions(db) == [1, 2, 3, 5]
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_discovery")["c"] == 1
    db.migrate()
    assert _versions(db) == [1, 2, 3, 4, 5]
    assert db.fetchone("SELECT COUNT(*) AS c FROM pool_evaluation_queue")["c"] == 0
