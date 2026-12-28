from __future__ import annotations

import json
import logging
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from memescope.config import QuoteConfig
from memescope.db import Database
from memescope.models import FieldValue, RiskDecision, to_iso
from memescope.paper import PaperEngine
from memescope.providers.base import ProviderBatch
from memescope.providers.demo import build_demo_snapshots
from memescope.providers.quote import (
    QUOTE_PROVIDER_LABEL,
    USDC_MINT,
    ReadOnlyQuoteProvider,
)
from memescope.risk import RiskEngine
from memescope.scanner import Scanner
from tests.helpers import FIXED_NOW, at, by_symbol, clone


def _good_live_snapshot(snapshots, *, decimals: int = 6):
    snapshot = clone(by_symbol(snapshots, "SYN-GOOD"))
    snapshot.synthetic = False
    snapshot.fields["base_token_decimals"] = FieldValue(
        value=decimals,
        observed_at=FIXED_NOW,
        source="fixture",
        synthetic=False,
        verified=True,
        chain=snapshot.chain,
        token_address=snapshot.token_address,
        pair_address=snapshot.pair_address,
        note="Fixture token decimals for quote sizing tests",
    )
    return snapshot


def _quote_payload(
    *,
    input_mint: str,
    output_mint: str,
    amount_raw: int,
    out_amount_raw: int,
    price_impact: float = -0.1,
    fee_bps: int = 10,
    request_id: str = "quote-1",
):
    return {
        "mode": "ultra",
        "inputMint": input_mint,
        "outputMint": output_mint,
        "inAmount": str(amount_raw),
        "outAmount": str(out_amount_raw),
        "priceImpact": price_impact,
        "feeBps": fee_bps,
        "router": "metis",
        "requestId": request_id,
        "transaction": None,
    }


def _quote_provider(config, handler, *, sleep_calls=None):
    config.quote.enabled = True
    provider = ReadOnlyQuoteProvider(
        config.quote,
        transport=httpx.MockTransport(handler),
        sleep_fn=(lambda delay: sleep_calls.append(delay)) if sleep_calls is not None else (lambda _delay: None),
        time_fn=lambda: 1000.0,
    )
    return provider


class _SingleSnapshotProvider:
    name = "live_fixture"
    planned_requests = 1

    def __init__(self, snapshots, *, synthetic: bool = True):
        self.snapshots = list(snapshots)
        self.synthetic = synthetic
        self.calls = 0

    async def fetch(self, chain, limit, now):
        self.calls += 1
        return ProviderBatch(
            snapshots=[clone(item) for item in self.snapshots],
            errors=[],
            source=self.name,
            synthetic=self.synthetic,
            requests_used=1,
        )


def test_quote_provider_single_get_keyless_contract_and_validation():
    calls: list[httpx.Request] = []
    token = "MintAddress111111111111111111111111111111111"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "GET"
        assert request.url.path == "/swap/v2/order"
        assert request.url.params["inputMint"] == USDC_MINT
        assert request.url.params["outputMint"] == token
        assert request.url.params["amount"] == "6000000"
        assert "authorization" not in request.headers
        assert "x-api-key" not in request.headers
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=USDC_MINT,
                output_mint=token,
                amount_raw=6_000_000,
                out_amount_raw=12_000_000_000,
            ),
        )

    config = QuoteConfig(enabled=True, min_interval_seconds=0.0)
    provider = ReadOnlyQuoteProvider(
        config,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _delay: None,
        time_fn=lambda: 1000.0,
    )
    result = provider.get_quote(USDC_MINT, token, 6_000_000, FIXED_NOW)
    assert result.ok is True
    assert result.status == "QUOTED"
    assert result.provider == QUOTE_PROVIDER_LABEL
    assert result.in_amount_raw == 6_000_000
    assert result.out_amount_raw == 12_000_000_000
    assert result.fee_bps == 10
    assert result.price_impact_pct == pytest.approx(-0.1)
    assert result.router == "metis"
    assert result.quote_id == "quote-1"
    assert result.observed_at == FIXED_NOW
    payload = result.serializable()
    assert payload["provider"] == QUOTE_PROVIDER_LABEL
    assert "not an executed trade" in payload["note"]
    serialized = json.dumps(payload)
    assert "api.jup.ag" not in serialized
    assert "https://" not in serialized
    assert len(calls) == 1
    assert "api.jup.ag" not in repr(provider)
    assert "https://" not in repr(provider)


@pytest.mark.parametrize(
    ("response", "expected_reason"),
    [
        (httpx.Response(429, text="rate limited"), "QUOTE_HTTP_429"),
        (httpx.Response(200, text="{not-json"), "QUOTE_MALFORMED_JSON"),
        (httpx.Response(200, json={"inputMint": USDC_MINT, "outputMint": "other"}), "QUOTE_MINT_MISMATCH"),
        (
            httpx.Response(
                200,
                json={
                    "inputMint": USDC_MINT,
                    "outputMint": "MintAddress111111111111111111111111111111111",
                    "inAmount": "1",
                    "outAmount": "2",
                },
            ),
            "QUOTE_IN_AMOUNT_MISMATCH",
        ),
        (
            httpx.Response(
                200,
                json={
                    "inputMint": USDC_MINT,
                    "outputMint": "MintAddress111111111111111111111111111111111",
                    "inAmount": "6000000",
                    "outAmount": "0",
                },
            ),
            "QUOTE_INVALID_OUT_AMOUNT",
        ),
        (
            httpx.Response(
                200,
                json={
                    "inputMint": USDC_MINT,
                    "outputMint": "MintAddress111111111111111111111111111111111",
                    "inAmount": "6000000",
                    "outAmount": "12000000000",
                    "feeBps": -3,
                },
            ),
            "QUOTE_INVALID_FEE_BPS",
        ),
    ],
)
def test_quote_provider_errors_do_not_retry(response, expected_reason):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return response

    provider = ReadOnlyQuoteProvider(
        QuoteConfig(enabled=True, min_interval_seconds=0.0),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _delay: None,
        time_fn=lambda: 1000.0,
    )
    result = provider.get_quote(
        USDC_MINT,
        "MintAddress111111111111111111111111111111111",
        6_000_000,
        FIXED_NOW,
    )
    assert result.ok is False
    assert result.reason == expected_reason
    assert calls["count"] == 1


def test_quote_provider_network_error_no_retry_and_local_rate_limit():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise httpx.ReadTimeout("timeout", request=request)

    provider = ReadOnlyQuoteProvider(
        QuoteConfig(enabled=True, min_interval_seconds=0.0),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _delay: None,
        time_fn=lambda: 1000.0,
    )
    result = provider.get_quote(
        USDC_MINT,
        "MintAddress111111111111111111111111111111111",
        6_000_000,
        FIXED_NOW,
    )
    assert result.ok is False
    assert result.reason == "QUOTE_NETWORK_ERROR:ReadTimeout"
    assert calls["count"] == 1

    windows = {"t": 100.0}
    sleeps: list[float] = []

    def clock() -> float:
        return windows["t"]

    def sleeper(delay: float) -> None:
        sleeps.append(delay)
        windows["t"] += delay

    def success_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=USDC_MINT,
                output_mint="MintAddress111111111111111111111111111111111",
                amount_raw=6_000_000,
                out_amount_raw=12_000_000_000,
            ),
        )

    config = QuoteConfig(enabled=True, min_interval_seconds=2.0, max_requests_per_minute=1)
    provider2 = ReadOnlyQuoteProvider(
        config,
        transport=httpx.MockTransport(success_handler),
        sleep_fn=sleeper,
        time_fn=clock,
    )
    first = provider2.get_quote(
        USDC_MINT, "MintAddress111111111111111111111111111111111", 6_000_000, FIXED_NOW
    )
    assert first.ok is True
    assert sleeps == []
    second = provider2.get_quote(
        USDC_MINT, "MintAddress111111111111111111111111111111111", 6_000_000, FIXED_NOW
    )
    assert second.ok is False
    assert second.reason == "QUOTE_LOCAL_RATE_LIMIT"


def test_quote_config_validates_base_url_without_echoing_secrets():
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="https"):
        QuoteConfig(enabled=True, base_url="http://api.example.invalid")
    secret = "SECRETQUOTE123"
    with pytest.raises(ValidationError) as exc_info:
        QuoteConfig(enabled=True, base_url=f"https://user:{secret}@api.example.invalid")
    assert secret not in str(exc_info.value)


def test_quote_secrets_in_hostname_and_path_never_reach_logs_errors_or_sqlite(
    caplog, config, snapshots
):
    secret = "quotesecret123"
    base_url = f"https://{secret}.example.invalid/{secret}/v2"
    token = "MintAddress111111111111111111111111111111111"
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        amount_raw = int(request.url.params["amount"])
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=USDC_MINT,
                output_mint=token,
                amount_raw=amount_raw,
                out_amount_raw=amount_raw * 2000,
            ),
        )

    quote_config = QuoteConfig(enabled=True, base_url=base_url, min_interval_seconds=0.0)
    provider = ReadOnlyQuoteProvider(
        quote_config,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _delay: None,
        time_fn=lambda: 1000.0,
    )
    assert secret not in repr(provider)
    assert secret not in provider.endpoint
    with caplog.at_level(logging.DEBUG):
        result = provider.get_quote(USDC_MINT, token, 6_000_000, FIXED_NOW)
    assert result.ok is True
    assert secret in seen_urls[0]
    assert secret not in json.dumps(result.serializable()).lower()
    assert secret not in caplog.text.lower()

    failing = ReadOnlyQuoteProvider(
        QuoteConfig(enabled=True, base_url=base_url, min_interval_seconds=0.0),
        transport=httpx.MockTransport(lambda request: httpx.Response(503, text="fixture")),
        sleep_fn=lambda _delay: None,
        time_fn=lambda: 1000.0,
    )
    error_result = failing.get_quote(USDC_MINT, token, 6_000_000, FIXED_NOW)
    assert error_result.reason == "QUOTE_HTTP_503"
    assert secret not in json.dumps(error_result.serializable()).lower()

    snapshot = _good_live_snapshot(snapshots)
    snapshot.token_address = token
    for field in snapshot.fields.values():
        field.token_address = None
    snapshot.fields["base_token_decimals"].token_address = token
    config.live_paper.enabled = True
    config.quote.enabled = True
    engine_provider = ReadOnlyQuoteProvider(
        QuoteConfig(enabled=True, base_url=base_url, min_interval_seconds=0.0),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=_quote_payload(
                    input_mint=USDC_MINT,
                    output_mint=token,
                    amount_raw=int(request.url.params["amount"]),
                    out_amount_raw=int(request.url.params["amount"]) * 2000,
                ),
            )
        ),
        sleep_fn=lambda _delay: None,
        time_fn=lambda: 1000.0,
    )
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=engine_provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    buy = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        snapshot_id=60,
        assessment_id=61,
    )
    assert buy.ok is True
    dumped = {}
    for table in ("orders", "trades", "positions", "ledger", "equity_marks"):
        dumped[table] = [dict(row) for row in db.fetchall(f"SELECT * FROM {table}")]
    dumped["journal"] = paper.journal()
    assert secret not in json.dumps(dumped).lower()


def test_live_paper_unknown_decimals_blocks_unfilled_without_mid_price_fill(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    del snapshot.fields["base_token_decimals"]
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise AssertionError("quote should not be requested when token decimals are unknown")

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    result = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        snapshot_id=70,
        assessment_id=71,
    )
    assert result.ok is False
    assert result.status == "BLOCKED"
    assert result.reason == "ENTRY_QUOTE_UNAVAILABLE"
    assert calls["count"] == 0
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert order["status"] == "BLOCKED"
    assert order["fill_result"] == "UNFILLED"
    assert order["quote_status"] == "UNKNOWN"
    assert order["filled_notional_usd"] == 0.0
    details = json.loads(order["details_json"])
    assert details["quote"]["reason"] == "TOKEN_DECIMALS_UNKNOWN"
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM positions")["c"] == 0
    assert paper.reconcile()["ok"] is True


def test_live_paper_buy_uses_quote_derived_price_and_reconciles(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        params = dict(request.url.params)
        assert params["inputMint"] == USDC_MINT
        assert params["outputMint"] == snapshot.token_address
        assert params["amount"] == "6000000"
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=USDC_MINT,
                output_mint=snapshot.token_address,
                amount_raw=6_000_000,
                out_amount_raw=12_000_000_000,
            ),
        )

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    result = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        assessment_id=7,
        snapshot_id=11,
        signal_reasons=["AUTHORITIES_REVOKED", "PAIR_AGE_WITHIN_WINDOW"],
    )
    assert result.ok is True
    assert result.status == "FILLED"
    assert len(requests) == 1
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert order["status"] == "FILLED"
    assert order["execution_label"] == "SIMULATED_PAPER"
    assert order["fill_result"] == "FILLED"
    assert order["quote_source"] == QUOTE_PROVIDER_LABEL
    assert order["quote_status"] == "QUOTED"
    assert order["signal_key"]
    assert order["quote_price_usd"] == pytest.approx(0.0005, abs=1e-10)
    assert order["quote_price_usd"] != pytest.approx(snapshot.fields["price_usd"].value, abs=1e-8)
    assert order["quote_observed_at"] == to_iso(FIXED_NOW)
    assert order["fee_usd"] > 0
    assert order["slippage_usd"] > 0
    assert order["effective_price_usd"] > order["quote_price_usd"]
    details = json.loads(order["details_json"])
    assert details["simulated"] is True
    assert details["execution_label"] == "SIMULATED_PAPER"
    assert details["fill_result"] == "FILLED"
    assert details["signal"]["side"] == "BUY"
    assert details["signal"]["snapshot_id"] == 11
    assert details["signal"]["assessment_id"] == 7
    assert details["signal"]["reasons"] == ["AUTHORITIES_REVOKED", "PAIR_AGE_WITHIN_WINDOW"]
    assert details["source_timestamps"]["snapshot_observed_at"] == to_iso(FIXED_NOW)
    assert details["quote"]["provider"] == QUOTE_PROVIDER_LABEL
    assert details["quote"]["status"] == "QUOTED"
    assert details["quote"]["out_amount_raw"] == 12_000_000_000
    assert details["quote"]["price_impact_pct"] == pytest.approx(-0.1)
    assert details["quote"]["fee_bps"] == 10
    assert details["quote"]["not_executed"] is True
    serialized_details = json.dumps(details)
    assert "api.jup.ag" not in serialized_details
    assert "https://" not in serialized_details
    trade = db.fetchone("SELECT * FROM trades WHERE id = ?", (result.trade_id,))
    assert trade["status"] == "OPEN"
    assert trade["execution_label"] == "SIMULATED_PAPER"
    assert trade["entry_quote_price_usd"] == pytest.approx(0.0005, abs=1e-10)
    position = paper.get_open_position()["position"]
    assert position["execution_label"] == "SIMULATED_PAPER"
    ledger = db.fetchall("SELECT * FROM ledger ORDER BY id ASC")
    assert all(row["execution_label"] == "SIMULATED_PAPER" for row in ledger)
    assert ledger[-1]["balance_after_usd"] == pytest.approx(paper.get_portfolio()["cash_balance_usd"])
    assert paper.reconcile()["ok"] is True
    journal = paper.journal()
    assert journal["simulation_label"] == "SIMULATED_PAPER"
    assert journal["pnl_label"] == "SIMULATED_PAPER_PNL"
    assert all(order["simulated"] is True for order in journal["orders"])
    assert all(trade["simulated"] is True for trade in journal["trades"])
    equity = paper.mark_equity(FIXED_NOW, None)
    assert equity["simulated"] is True
    assert equity["pnl_label"] == "SIMULATED_PAPER_PNL"


def test_live_paper_quote_unavailable_records_unfilled_unknown_and_is_idempotent(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, text="rate limited")

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    first = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        assessment_id=9,
        snapshot_id=12,
        signal_reasons=["RISK_REASON_X"],
    )
    assert first.ok is False
    assert first.status == "BLOCKED"
    assert first.reason == "ENTRY_QUOTE_UNAVAILABLE"
    assert calls["count"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM positions")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM ledger")["c"] == 1
    assert paper.get_portfolio()["cash_balance_usd"] == pytest.approx(30.0)
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (first.order_id,))
    assert order["status"] == "BLOCKED"
    assert order["fill_result"] == "UNFILLED"
    assert order["quote_status"] == "UNKNOWN"
    assert order["quote_source"] == QUOTE_PROVIDER_LABEL
    assert order["filled_notional_usd"] == 0.0
    details = json.loads(order["details_json"])
    assert details["fill_result"] == "UNFILLED"
    assert details["quote_status"] == "UNKNOWN"
    assert details["quote"]["status"] == "QUOTE_ERROR"
    assert details["quote"]["reason"] == "QUOTE_HTTP_429"
    assert details["signal"]["side"] == "BUY"
    assert details["signal"]["reasons"] == ["RISK_REASON_X"]
    assert details["signal_key"] == order["signal_key"]

    second = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        assessment_id=9,
        snapshot_id=12,
        signal_reasons=["RISK_REASON_X"],
    )
    assert second.order_id == first.order_id
    assert second.detail == "IDEMPOTENT_REPLAY_EXISTING_ORDER"
    assert calls["count"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM orders")["c"] == 1
    assert paper.reconcile()["ok"] is True


def test_live_paper_disabled_quote_source_marks_buy_unfilled_without_mid_price_fill(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    config.live_paper.enabled = True
    config.quote.enabled = False
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=None, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    result = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        snapshot_id=1,
        assessment_id=2,
    )
    assert result.ok is False
    assert result.status == "BLOCKED"
    assert result.reason == "ENTRY_QUOTE_UNAVAILABLE"
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert order["quote_source"] == "quote_disabled"
    details = json.loads(order["details_json"])
    assert details["quote"]["reason"] == "QUOTE_SOURCE_DISABLED"
    assert order["fill_result"] == "UNFILLED"
    assert order["quote_status"] == "UNKNOWN"
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0


def test_live_paper_partial_fill_requests_quote_for_filled_size(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    snapshot.fields["liquidity_usd"].value = 2000.0
    seen_amounts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        amount = request.url.params["amount"]
        seen_amounts.append(amount)
        amount_raw = int(amount)
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=USDC_MINT,
                output_mint=snapshot.token_address,
                amount_raw=amount_raw,
                out_amount_raw=amount_raw * 2000,
            ),
        )

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    result = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="TEST_PARTIAL_QUOTE",
        snapshot_id=3,
        assessment_id=4,
    )
    assert result.ok is True
    assert result.status == "PARTIAL"
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert order["fill_ratio"] == pytest.approx(0.65, abs=1e-8)
    assert order["filled_notional_usd"] == pytest.approx(3.9, abs=1e-8)
    assert order["quote_price_usd"] == pytest.approx(0.0005, abs=1e-10)
    assert seen_amounts == ["3900000"]
    details = json.loads(order["details_json"])
    assert details["quote"]["in_amount_raw"] == 3_900_000
    assert paper.reconcile()["ok"] is True


def test_live_paper_buy_is_idempotent_across_restart(tmp_path, config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        amount_raw = int(request.url.params["amount"])
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=USDC_MINT,
                output_mint=snapshot.token_address,
                amount_raw=amount_raw,
                out_amount_raw=amount_raw * 2000,
            ),
        )

    config.live_paper.enabled = True
    config.quote.enabled = True
    path = tmp_path / "live-paper-idempotent.db"
    db1 = Database(str(path))
    paper1 = PaperEngine(
        db1,
        config,
        quote_source=_quote_provider(config, handler),
        require_live_quotes=True,
    )
    paper1.ensure_portfolio(FIXED_NOW)
    first = paper1.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_88.00",
        assessment_id=20,
        snapshot_id=21,
    )
    assert first.ok is True
    assert len(calls) == 1
    counts_before = {
        table: db1.fetchone(f"SELECT COUNT(*) AS c FROM {table}")["c"]
        for table in ("orders", "trades", "positions", "ledger")
    }
    assert counts_before["orders"] == 1
    assert counts_before["trades"] == 1
    assert counts_before["positions"] == 1

    db2 = Database(str(path))
    paper2 = PaperEngine(
        db2,
        config,
        quote_source=_quote_provider(config, handler),
        require_live_quotes=True,
    )
    second = paper2.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_88.00",
        assessment_id=20,
        snapshot_id=21,
    )
    assert second.ok is True
    assert second.order_id == first.order_id
    assert second.trade_id == first.trade_id
    assert second.detail == "IDEMPOTENT_REPLAY_EXISTING_ORDER"
    assert len(calls) == 1
    counts_after = {
        table: db2.fetchone(f"SELECT COUNT(*) AS c FROM {table}")["c"]
        for table in ("orders", "trades", "positions", "ledger")
    }
    assert counts_after == counts_before
    assert paper2.reconcile()["ok"] is True


def test_live_paper_sell_uses_quote_and_reconciles_exit(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        amount_raw = int(params["amount"])
        if params["inputMint"] == USDC_MINT:
            return httpx.Response(
                200,
                json=_quote_payload(
                    input_mint=USDC_MINT,
                    output_mint=snapshot.token_address,
                    amount_raw=amount_raw,
                    out_amount_raw=amount_raw * 2000,
                ),
            )
        assert params["inputMint"] == snapshot.token_address
        assert params["outputMint"] == USDC_MINT
        out_raw = max(1, int(Decimal(amount_raw) * Decimal("0.0006")))
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=snapshot.token_address,
                output_mint=USDC_MINT,
                amount_raw=amount_raw,
                out_amount_raw=out_raw,
                price_impact=0.2,
                fee_bps=12,
                request_id="sell-quote-1",
            ),
        )

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    buy = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        snapshot_id=30,
        assessment_id=31,
    )
    assert buy.ok is True

    exit_time = FIXED_NOW + timedelta(minutes=2)
    exit_snapshot = at(snapshot, exit_time, price=0.00035)
    sell = paper.close_position(
        now=exit_time,
        exit_reason="TEST_EXIT",
        snapshot=exit_snapshot,
        snapshot_id=32,
        assessment_id=33,
        signal_reasons=["TEST_EXIT_REASON"],
    )
    assert sell.ok is True
    assert sell.status == "FILLED"
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (sell.order_id,))
    assert order["side"] == "SELL"
    assert order["status"] == "FILLED"
    assert order["execution_label"] == "SIMULATED_PAPER"
    assert order["fill_result"] == "FILLED"
    assert order["quote_source"] == QUOTE_PROVIDER_LABEL
    assert order["quote_status"] == "QUOTED"
    assert order["quote_price_usd"] == pytest.approx(0.0006, abs=2e-9)
    assert order["quote_price_usd"] != pytest.approx(exit_snapshot.fields["price_usd"].value, abs=1e-8)
    assert order["reason"] == "TEST_EXIT"
    details = json.loads(order["details_json"])
    assert details["exit_reason"] == "TEST_EXIT"
    assert details["signal"]["side"] == "SELL"
    assert details["signal"]["reasons"] == ["TEST_EXIT_REASON"]
    assert details["quote"]["status"] == "QUOTED"
    assert details["quote"]["price_impact_pct"] == pytest.approx(0.2)
    assert details["fill_result"] == "FILLED"
    assert details["simulated"] is True
    trade = db.fetchone("SELECT * FROM trades WHERE id = ?", (buy.trade_id,))
    assert trade["status"] == "CLOSED"
    assert trade["exit_reason"] == "TEST_EXIT"
    assert trade["exit_quote_price_usd"] == pytest.approx(0.0006, abs=2e-9)
    assert trade["execution_label"] == "SIMULATED_PAPER"
    assert paper.get_open_position() is None
    assert paper.reconcile()["ok"] is True


@pytest.mark.parametrize(
    ("decision_label", "sell_price", "snapshot_price", "expected_exit_reason"),
    [
        ("PAPER_BUY_CANDIDATE", "0.00040", 0.00060, "STOP_LOSS"),
        ("HOLD_INSUFFICIENT_DATA", "0.00050", 0.00080, "RISK_DETERIORATION"),
        ("PAPER_BUY_CANDIDATE", "0.00080", 0.00035, "TAKE_PROFIT"),
    ],
)
def test_live_paper_uses_existing_exit_rules_with_live_quotes_only(
    config, snapshots, decision_label, sell_price, snapshot_price, expected_exit_reason
):
    snapshot = _good_live_snapshot(snapshots)

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        amount_raw = int(params["amount"])
        if params["inputMint"] == USDC_MINT:
            return httpx.Response(
                200,
                json=_quote_payload(
                    input_mint=USDC_MINT,
                    output_mint=snapshot.token_address,
                    amount_raw=amount_raw,
                    out_amount_raw=amount_raw * 2000,
                ),
            )
        out_raw = max(1, int(Decimal(amount_raw) * Decimal(sell_price)))
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=snapshot.token_address,
                output_mint=USDC_MINT,
                amount_raw=amount_raw,
                out_amount_raw=out_raw,
            ),
        )

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    buy = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        snapshot_id=40,
        assessment_id=41,
    )
    assert buy.ok is True
    exit_time = FIXED_NOW + timedelta(minutes=2)
    exit_snapshot = at(snapshot, exit_time, price=float(snapshot_price))
    decision = RiskDecision(
        token_address=snapshot.token_address,
        pair_address=snapshot.pair_address,
        chain=snapshot.chain,
        symbol=snapshot.symbol,
        score=80.0 if decision_label == "PAPER_BUY_CANDIDATE" else 40.0,
        label=decision_label,
        reasons=["TEST_DECISION_REASON"],
        breakdown=[],
        assessed_at=exit_time,
    )
    result = paper.evaluate_open_position(
        now=exit_time,
        snapshot=exit_snapshot,
        decision=decision,
        snapshot_id=42,
        assessment_id=43,
    )
    assert result is not None
    assert result.ok is True
    assert result.reason == expected_exit_reason
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert order["quote_price_usd"] == pytest.approx(float(sell_price), abs=2e-9)
    assert order["reason"] == expected_exit_reason
    trade = db.fetchone("SELECT * FROM trades WHERE id = ?", (buy.trade_id,))
    assert trade["exit_reason"] == expected_exit_reason
    assert paper.reconcile()["ok"] is True


def test_live_paper_exit_quote_unavailable_blocks_without_mid_price_sell(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["calls"] == 1:
            amount_raw = int(request.url.params["amount"])
            return httpx.Response(
                200,
                json=_quote_payload(
                    input_mint=USDC_MINT,
                    output_mint=snapshot.token_address,
                    amount_raw=amount_raw,
                    out_amount_raw=amount_raw * 2000,
                ),
            )
        return httpx.Response(503, text="fixture unavailable")

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    buy = paper.execute_buy(
        snapshot=snapshot,
        now=FIXED_NOW,
        requested_notional_usd=6.0,
        reason="AUTO_ENTRY_SCORE_90.00",
        snapshot_id=50,
        assessment_id=51,
    )
    assert buy.ok is True
    exit_time = FIXED_NOW + timedelta(minutes=2)
    exit_snapshot = at(snapshot, exit_time, price=0.00060)
    ledger_before = db.fetchone("SELECT COUNT(*) AS c FROM ledger")["c"]
    cash_before = paper.get_portfolio()["cash_balance_usd"]
    result = paper.close_position(
        now=exit_time,
        exit_reason="RISK_DETERIORATION",
        snapshot=exit_snapshot,
        snapshot_id=52,
        assessment_id=53,
    )
    assert result.ok is False
    assert result.status == "BLOCKED"
    assert result.reason == "EXIT_QUOTE_UNAVAILABLE"
    assert paper.get_open_position() is not None
    assert db.fetchone("SELECT COUNT(*) AS c FROM ledger")["c"] == ledger_before
    assert paper.get_portfolio()["cash_balance_usd"] == pytest.approx(cash_before)
    order = db.fetchone("SELECT * FROM orders WHERE id = ?", (result.order_id,))
    assert order["status"] == "BLOCKED"
    assert order["fill_result"] == "UNFILLED"
    assert order["quote_status"] == "UNKNOWN"
    assert order["quote_source"] == QUOTE_PROVIDER_LABEL
    details = json.loads(order["details_json"])
    assert details["quote"]["reason"] == "QUOTE_HTTP_503"
    assert details["signal"]["exit_reason"] == "RISK_DETERIORATION"
    assert paper.reconcile()["ok"] is True


def test_scanner_live_paper_wires_optional_quote_source_and_equity_mark(config, snapshots):
    snapshot = _good_live_snapshot(snapshots)
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        params = dict(request.url.params)
        amount_raw = int(params["amount"])
        if params["inputMint"] == USDC_MINT:
            return httpx.Response(
                200,
                json=_quote_payload(
                    input_mint=USDC_MINT,
                    output_mint=snapshot.token_address,
                    amount_raw=amount_raw,
                    out_amount_raw=amount_raw * 2000,
                ),
            )
        return httpx.Response(
            200,
            json=_quote_payload(
                input_mint=snapshot.token_address,
                output_mint=USDC_MINT,
                amount_raw=amount_raw,
                out_amount_raw=max(1, int(Decimal(amount_raw) * Decimal("0.0005"))),
            ),
        )

    config.live_paper.enabled = True
    config.quote.enabled = True
    provider = _quote_provider(config, handler)
    db = Database(":memory:")
    paper = PaperEngine(db, config, quote_source=provider, require_live_quotes=True)
    paper.ensure_portfolio(FIXED_NOW)
    market_provider = _SingleSnapshotProvider([snapshot], synthetic=False)
    scanner = Scanner(
        db=db,
        config=config,
        provider=market_provider,
        risk=RiskEngine(config),
        paper=paper,
    )
    import asyncio

    first = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert first.passed == 1
    assert state["calls"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM orders WHERE status = 'FILLED'")["c"] == 1
    assert paper.get_open_position() is not None
    assert paper.reconcile()["ok"] is True

    second_time = FIXED_NOW + timedelta(seconds=20)
    second = asyncio.run(scanner.run_scan(now=second_time))
    assert state["calls"] >= 2
    marks = db.fetchall("SELECT * FROM equity_marks ORDER BY id ASC")
    assert marks
    assert marks[-1]["execution_label"] == "SIMULATED_PAPER"
    assert paper.reconcile()["ok"] is True


def test_no_passing_pools_records_zero_trades_with_reasons(config, snapshots):
    young = []
    for index, letter in enumerate("ABCDEFGHJKLM"):
        item = clone(by_symbol(snapshots, "SYN-GOOD"))
        item.synthetic = True
        item.symbol = f"YOUNG{letter}"
        item.token_address = item.token_address[:-1] + letter
        item.pair_address = item.pair_address[:-1] + letter
        for field in item.fields.values():
            field.token_address = None
            field.pair_address = None
        aged = to_iso(FIXED_NOW - timedelta(seconds=120))
        item.fields["pair_created_at"].value = aged
        item.fields["pair_created_at"].source_timestamp = FIXED_NOW - timedelta(seconds=120)
        young.append(item)
    provider = _SingleSnapshotProvider(young)
    db = Database(":memory:")
    paper = PaperEngine(db, config)
    paper.ensure_portfolio(FIXED_NOW)
    scanner = Scanner(
        db=db,
        config=config,
        provider=provider,
        risk=RiskEngine(config),
        paper=paper,
    )
    import asyncio

    outcome = asyncio.run(scanner.run_scan(now=FIXED_NOW))
    assert outcome.passed == 0
    assert outcome.rejected == 12
    assert outcome.paper_results == []
    assert db.fetchone("SELECT COUNT(*) AS c FROM orders")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM trades")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM positions")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM ledger")["c"] == 1
    assert paper.get_portfolio()["cash_balance_usd"] == pytest.approx(30.0)
    assessments = db.fetchall("SELECT label, reasons_json FROM assessments")
    assert len(assessments) == 12
    assert all(row["label"] == "REJECT" for row in assessments)
    assert all("PAIR_TOO_NEW" in json.loads(row["reasons_json"]) for row in assessments)
    assert paper.reconcile()["ok"] is True


def test_live_paper_cli_displays_banner_and_requires_explicit_flags(tmp_path, monkeypatch, capsys):
    from memescope import collect, live
    from memescope.scanner import ScanOutcome

    captured_configs: list = []

    class _FakeScanner:
        class _Provider:
            name = "geckoterminal_keyless"
            synthetic = False

        provider = _Provider()

        async def run_scan(self, *, trigger="manual", now=None):
            return ScanOutcome(
                scan_id=1,
                status="COMPLETED",
                trigger=trigger,
                provider="geckoterminal_keyless",
                synthetic=False,
                started_at=to_iso(FIXED_NOW),
                finished_at=to_iso(FIXED_NOW),
                coverage={},
            )

    def fake_build_live_scanner(config, *, db_path=None):
        captured_configs.append(config)
        return _FakeScanner()

    monkeypatch.setattr(collect, "build_live_scanner", fake_build_live_scanner)
    exit_code = live.main(
        ["--live-data", "--paper", "--scans", "1", "--db", str(tmp_path / "cli-live.db")]
    )
    output = capsys.readouterr().out
    assert exit_code == 0
    assert "LIVE" in output
    assert "PAPER" in output
    assert "SIMULATED" in output
    payload = json.loads(output.splitlines()[-1])
    assert payload["paper_trading_only"] is True
    assert payload["scans_completed"] == 1
    assert captured_configs and captured_configs[-1].live_paper.enabled is True
    assert captured_configs[-1].quote.enabled is False

    exit_code2 = collect.main(["--live-data", "--scans", "1", "--db", str(tmp_path / "bad.db")])
    assert exit_code2 == 1
    bad_output = capsys.readouterr().out
    assert "--live-data and --paper must be used together" in bad_output
