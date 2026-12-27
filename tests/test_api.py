from __future__ import annotations

import json

from fastapi.testclient import TestClient

from memescope.app import create_app


def test_dashboard_scan_backtest_and_exports_are_auditable(config):
    app = create_app(config, start_background=False)
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert 'dir="rtl"' in index.text
        assert "فقط معامله کاغذی" in index.text
        assert "SYNTHETIC" in index.text
        assert "default-src 'self'" in index.headers["content-security-policy"]
        assert index.headers["x-content-type-options"] == "nosniff"
        assert "access-control-allow-origin" not in index.headers

        static = client.get("/static/app.js")
        assert static.status_code == 200

        health = client.get("/healthz")
        assert health.json() == {"status": "ok", "mode": "paper-only"}

        scan = client.post("/api/scans")
        assert scan.status_code == 200
        scan_data = scan.json()
        assert scan_data["status"] == "COMPLETED"
        assert scan_data["synthetic"] is True
        assert scan_data["tokens_seen"] == 9
        assert scan_data["held"] == 3
        assert scan_data["rejected"] == 5
        assert scan_data["coverage"]["returned"] == 9
        assert scan_data["coverage"]["evaluated"] == 9
        assert scan_data["coverage"]["queued"] == 0
        assert scan_data["coverage"]["excluded"] == 0

        dashboard = client.get("/api/dashboard").json()
        assert dashboard["paper_trading_only"] is True
        assert dashboard["synthetic"] is True
        assert dashboard["provider"]["synthetic"] is True
        assert dashboard["open_position"] is not None
        assert dashboard["open_position"]["position"]["symbol"] == "SYN-GOOD"
        assert dashboard["paper"]["cash_balance_usd"] < 30.0
        assert dashboard["reconciliation"]["ok"] is True
        assert dashboard["last_scan"]["status"] == "COMPLETED"
        assert dashboard["limits"]["min_score"] == 65.0
        assert "unvalidated" in dashboard["limits"]["notes"].lower()

        tokens = client.get("/api/tokens?limit=50").json()
        assert tokens["count"] == 9
        assert tokens["synthetic"] is True
        labels = {item["label"] for item in tokens["items"]}
        assert labels == {"PAPER_BUY_CANDIDATE", "HOLD_INSUFFICIENT_DATA", "REJECT"}
        assert all(item["synthetic"] is True for item in tokens["items"])
        sample = tokens["items"][0]
        assert "snapshot" in sample
        assert "fields" in sample["snapshot"]
        assert all("source" in field and "synthetic" in field for field in sample["snapshot"]["fields"].values())
        assert sample["breakdown"]

        journal = client.get("/api/journal?limit=50").json()
        assert journal["reconciliation"]["ok"] is True
        assert any(order["side"] == "BUY" and order["status"] == "FILLED" for order in journal["orders"])
        assert any(entry["entry_type"] == "OPENING_BALANCE" for entry in journal["ledger"])

        backtest = client.post("/api/backtest")
        assert backtest.status_code == 200
        report = backtest.json()
        assert report["synthetic"] is True
        assert report["reconciled"] is True
        assert report["metrics"]["sample_size"] == 3
        latest = client.get("/api/backtest").json()["report"]
        assert latest is not None
        assert latest["mode"] == "SYNTHETIC_HISTORICAL_BACKTEST"

        export = client.get("/api/export.json")
        assert export.status_code == 200
        payload = json.loads(export.text)
        assert payload["paper_trading_only"] is True
        assert payload["synthetic"] is True
        assert payload["journal"]["reconciliation"]["ok"] is True
        assert payload["backtest"]["metrics"]["sample_size"] == 3

        trades_csv = client.get("/api/export.csv")
        assert trades_csv.status_code == 200
        assert "realized_pnl_usd" in trades_csv.text
        assert "FORWARD_PAPER" in trades_csv.text
        tokens_csv = client.get("/api/tokens.csv")
        assert tokens_csv.status_code == 200
        assert "SYN-GOOD" in tokens_csv.text
        assert "missing_critical" in tokens_csv.text
        ledger_csv = client.get("/api/ledger.csv")
        assert "OPENING_BALANCE" in ledger_csv.text
        assert "BUY_NOTIONAL" in ledger_csv.text


def test_manual_paper_close_requires_confirmation_and_reconciles(config):
    app = create_app(config, start_background=False)
    with TestClient(app) as client:
        assert client.post("/api/scans").json()["status"] == "COMPLETED"
        wrong = client.post("/api/paper/close", json={"confirm": "YES"})
        assert wrong.status_code == 400

        closed = client.post("/api/paper/close", json={"confirm": "CLOSE PAPER POSITION"})
        assert closed.status_code == 200
        data = closed.json()
        assert data["ok"] is True
        assert data["status"] == "FILLED"
        assert data["reason"] == "USER_PAPER_CLOSE"

        dashboard = client.get("/api/dashboard").json()
        assert dashboard["open_position"] is None
        assert dashboard["reconciliation"]["ok"] is True
        assert dashboard["paper"]["metrics"]["closed_trade_count"] == 1

        second = client.post("/api/paper/close", json={"confirm": "CLOSE PAPER POSITION"})
        assert second.status_code == 200
        assert second.json()["reason"] == "NO_OPEN_PAPER_POSITION"


def test_backtest_api_returns_clear_validation_error_for_unassociable_history(config):
    """A history row whose pair cannot be safely associated is a 400 with a clear detail."""

    app = create_app(config, start_background=False)
    with TestClient(app) as client:
        def broken_history(bars):
            raise ValueError("Bar identity does not match its snapshot pair")

        app.state.services.backtester.run = broken_history
        response = client.post("/api/backtest")
        assert response.status_code == 400
        assert "identity" in response.json()["detail"].lower()


def test_evaluation_endpoints_and_replay_limits_are_reported(config):
    app = create_app(config, start_background=False)
    with TestClient(app) as client:
        cfg = client.get("/api/config").json()
        assert cfg["provider"]["discovery_scope"] == "synthetic_fixtures_not_market_data"
        assert "api_key" not in json.dumps(cfg).lower()

        empty = client.get("/api/evaluations/latest").json()["report"]
        assert empty is None
        first = client.post("/api/evaluations/run")
        assert first.status_code == 200
        first_report = first.json()
        assert first_report["sample"]["discovered_pools"] == 0
        assert first_report["viability"]["status"] == "not_enough_evidence_to_assess_profitability"
        assert first_report["viability"]["is_proof_of_profitability"] is False
        assert len(first_report["rules"]["hash"]) == 64

        assert client.post("/api/scans").json()["status"] == "COMPLETED"
        second = client.post("/api/evaluations/run")
        assert second.status_code == 200
        report = second.json()
        assert report["synthetic"] is True
        assert "SYNTHETIC" in report["synthetic_warning"]
        assert report["sample"]["discovered_pools"] == 9
        assert report["sample"]["candidates"] == 9
        assert report["sample"]["candidate_labels"]["HOLD_INSUFFICIENT_DATA"] == 3
        assert report["sample"]["candidate_labels"]["REJECT"] == 5
        assert len(report["candidates"]) == 9
        assert any(item["label"] == "REJECT" for item in report["candidates"])
        assert report["baseline"]["available"] is False
        assert report["segments"]["no_tuning_on_test"] is True
        assert report["viability"]["status"] == "not_enough_evidence_to_assess_profitability"
        assert "NO_CLOSED_PAPER_TRADES" in report["viability"]["reasons"]
        dashboard = client.get("/api/dashboard").json()
        assert "Stop-loss is checked only at scan/decision times" in dashboard["stop_loss_check_note"]
        assert dashboard["stop_loss_check_interval_seconds"] == dashboard["scan_interval_seconds"]

        latest = client.get("/api/evaluations/latest").json()["report"]
        assert latest is not None
        assert latest["evaluation_id"] == report["evaluation_id"]

        replay = client.post("/api/replay/run")
        assert replay.status_code == 400
        assert "No provider replay bars" in replay.json()["detail"]


def test_provider_status_reports_live_vs_synthetic_freshness_errors_and_counts(config):
    app = create_app(config, start_background=False)
    with TestClient(app) as client:
        assert client.get("/api/config").json()["provider"]["data_label"] == "SYNTHETIC_FIXTURE"
        assert client.post("/api/scans").json()["status"] == "COMPLETED"
        dashboard = client.get("/api/dashboard").json()
        status = dashboard["provider_status"]
        assert dashboard["provider_freshness"] == status
        assert status["data_label"] == "SYNTHETIC_FIXTURE"
        assert status["synthetic"] is True
        assert status["last_success_at"] is not None
        assert status["last_error"] is None
        assert status["latest_observation_at"] is not None
        assert status["record_count"] == 9
        assert status["record_counts"]["snapshots"] == 9
        assert status["record_counts"]["scans"] == 1
        assert status["source_freshness"] in {"FRESH", "STALE"}
        assert "latest pools returned by provider" in status["coverage_note"]

        app.state.services.db.execute(
            """
            INSERT INTO scans(started_at, finished_at, trigger_type, provider, mode, status,
                              synthetic, tokens_seen, passed, held, rejected, error, meta_json)
            VALUES (?, ?, 'smoke', 'synthetic_demo', 'DEMO_SYNTHETIC', 'FAILED', 1, 0, 0, 0, 0, ?, '{}')
            """,
            ("2026-01-15T12:01:00.000Z", "2026-01-15T12:01:01.000Z", "PROVIDER_TIMEOUT"),
        )
        failed_status = client.get("/api/dashboard").json()["provider_status"]
        assert failed_status["last_error"] == "PROVIDER_TIMEOUT"
        assert failed_status["last_error_at"] == "2026-01-15T12:01:01.000Z"
        assert failed_status["last_success_at"] is not None

    live_config = config.model_copy(deep=True)
    live_config.data_mode = "geckoterminal"
    live_config.geckoterminal.enabled = True
    live_app = create_app(live_config, start_background=False)
    with TestClient(live_app) as live_client:
        index = live_client.get("/")
        assert "LIVE_PROVIDER_DATA" in index.text
        assert live_client.get("/api/config").json()["provider"]["data_label"] == "LIVE_PROVIDER_DATA"
        live_status = live_client.get("/api/dashboard").json()["provider_status"]
        assert live_status["data_label"] == "LIVE_PROVIDER_DATA"
        assert live_status["synthetic"] is False
        assert live_status["source_freshness"] == "NO_DATA"
        assert live_status["record_count"] == 0
        assert live_status["last_error"] is None


def test_api_has_no_docs_or_live_order_endpoints(config):
    app = create_app(config, start_background=False)
    with TestClient(app) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        assert client.post("/api/live/order", json={}).status_code == 404
        assert client.post("/api/paper/order", json={}).status_code == 404
        assert client.delete("/api/paper/close").status_code == 405

        cfg = client.get("/api/config").json()
        assert cfg["paper_trading_only"] is True
        serialized = json.dumps(cfg).lower()
        assert "private_key" not in serialized
        assert "seed_phrase" not in serialized
        assert "api_key" not in serialized
