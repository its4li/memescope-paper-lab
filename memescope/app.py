from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from memescope.config import Config, load_config
from memescope.providers.base import MarketDataProvider, UnavailableProvider
from memescope.providers.demo import DemoProvider
from memescope.providers.dexscreener import DexScreenerReadOnlyProvider
from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
from memescope.services import AppServices

BASE_DIR = Path(__file__).resolve().parent

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("memescope.app")


def build_provider(config: Config) -> MarketDataProvider:
    if config.data_mode == "demo":
        return DemoProvider()
    if config.data_mode == "dexscreener" and config.dexscreener.enabled:
        return DexScreenerReadOnlyProvider(
            base_url=config.dexscreener.base_url,
            timeout_seconds=config.dexscreener.timeout_seconds,
            search_queries=config.dexscreener.search_queries,
            chains=config.dexscreener.chains,
        )
    if config.data_mode == "geckoterminal" and config.geckoterminal.enabled:
        return GeckoTerminalReadOnlyProvider(config.geckoterminal)
    return UnavailableProvider("unavailable", "No read-only data provider is configured")


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "Cache-Control": "no-store",
}


def create_app(config: Config | None = None, *, start_background: bool | None = None) -> FastAPI:
    resolved = config or load_config()
    resolved.ensure_safe_mode()
    if start_background is None:
        # No always-running collector starts automatically on app launch. Use the
        # dashboard/API scan or the manually started bounded collection command.
        start_background = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        services: AppServices = app.state.services
        services.recover_orphaned_scans()
        if app.state.start_background:
            await services.start()
        try:
            yield
        finally:
            await services.stop()

    app = FastAPI(
        title=resolved.app.name,
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.config = resolved
    app.state.start_background = bool(start_background)
    app.state.services = AppServices(resolved, build_provider(resolved))

    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        if request.method in {"PUT", "PATCH", "DELETE"}:
            return JSONResponse({"detail": "Method not allowed"}, status_code=405)
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers[key] = value
        return response

    def services(request: Request) -> AppServices:
        return request.app.state.services

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error("Unhandled request error type=%s path=%s", type(exc).__name__, request.url.path)
        return JSONResponse({"detail": "Internal error"}, status_code=500)

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> Response:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "app_name": resolved.app.name,
                "synthetic": bool(services(request).provider.synthetic),
                "data_label": services(request).provider_data_label(),
                "demo_label": resolved.app.demo_mode_label,
                "scan_interval_seconds": resolved.effective_scan_interval_seconds(),
                "provider_name": resolved.data_mode,
            },
        )

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok", "mode": "paper-only"}

    @app.get("/api/config")
    def api_config(request: Request) -> dict:
        svc = services(request)
        cfg = request.app.state.config
        return {
            "paper_trading_only": True,
            "simulation_label": "SIMULATED_PAPER",
            "pnl_label": "SIMULATED_PAPER_PNL",
            "live_paper": {
                "enabled": bool(cfg.live_paper.enabled),
                "paper_only": True,
                "require_order_quotes": bool(cfg.live_paper.require_order_quotes),
                "banner": cfg.live_paper.banner,
            },
            "quote": {
                "enabled": bool(cfg.quote.enabled),
                "provider": "readonly_quote_v2",
                "single_get_no_retries": True,
                "note": "Optional read-only quote for paper sizing; not an executed trade.",
            },
            "provider": {
                "name": svc.provider.name,
                "synthetic": bool(svc.provider.synthetic),
                "data_label": svc.provider_data_label(),
                "discovery_scope": svc.provider_discovery_scope(),
                "limits": svc.provider_limits(),
            },
            "data_mode": cfg.data_mode,
            "demo_mode_label": cfg.app.demo_mode_label if svc.provider.synthetic else None,
            "scan_interval_seconds": cfg.effective_scan_interval_seconds(),
            "stale_after_seconds": cfg.app.stale_after_seconds,
            "max_tokens_per_scan": cfg.app.max_tokens_per_scan,
            "max_queue_size": cfg.app.max_queue_size,
            "max_requests_per_minute": cfg.app.max_requests_per_minute,
            "attribution": {
                "provider": svc.provider.name,
                "text": "Powered by CoinGecko" if cfg.data_mode == "geckoterminal" else None,
                "keyless_geckoterminal": cfg.data_mode == "geckoterminal",
                "documentation": "https://docs.coingecko.com/docs/keyless-public-api",
            },
            "paper": {
                "starting_balance_usd": cfg.paper.starting_balance_usd,
                "max_open_positions": cfg.paper.max_open_positions,
                "min_score": cfg.paper.min_score,
                "stop_loss_pct": cfg.paper.stop_loss_pct,
                "take_profit_pct": cfg.paper.take_profit_pct,
                "notes": cfg.paper.notes,
            },
            "notes": [
                "Paper trading only. Real orders and wallets are not implemented.",
                "Demo data is SYNTHETIC and is not market data.",
                "Risk scores are rule outputs, not probabilities or safety guarantees.",
                "Provider discovery is limited: GeckoTerminal new_pools is only the first page (max 20 pools, recent 48h window), not complete Solana coverage.",
                "OHLCV candles are market marks, not guaranteed executable fill prices; discovery first_seen_at comes only from local observations.",
                "Stop-loss is checked at scan intervals, not continuously; gaps or missed scans can breach it before the next simulated exit.",
            ],
        }

    @app.get("/api/dashboard")
    def api_dashboard(request: Request) -> dict:
        return services(request).dashboard()

    @app.get("/api/readiness")
    def api_readiness(request: Request) -> dict:
        return services(request).product_readiness()

    @app.get("/api/tokens")
    def api_tokens(request: Request, limit: int = 200) -> dict:
        svc = services(request)
        items = svc.token_table(limit=limit)
        return {
            "items": items,
            "count": len(items),
            "synthetic": bool(svc.provider.synthetic),
            "demo_label": resolved.app.demo_mode_label if svc.provider.synthetic else None,
            "note": "Includes PASS-eligible, HOLD, and REJECT rows so filtering is auditable.",
        }

    @app.get("/api/tokens/{pair_address}/assessments")
    def api_assessments(request: Request, pair_address: str) -> dict:
        if not 32 <= len(pair_address) <= 44:
            raise HTTPException(status_code=400, detail="Invalid pair address")
        return {"items": services(request).assessments_for_pair(pair_address, limit=50)}

    @app.get("/api/journal")
    def api_journal(request: Request, limit: int = 200) -> dict:
        return services(request).journal(limit=limit)

    @app.get("/api/scans")
    def api_scans(request: Request, limit: int = 20) -> dict:
        return {"items": services(request).scan_history(limit=limit)}

    @app.post("/api/scans")
    async def api_run_scan(request: Request) -> dict:
        svc = services(request)
        outcome = await svc.scan_now()
        return {
            **outcome.serializable(),
            "already_running": outcome.status == "BUSY",
        }

    @app.post("/api/paper/close")
    async def api_close(request: Request) -> dict:
        svc = services(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        confirm = body.get("confirm") if isinstance(body, dict) else None
        try:
            return svc.manual_close(str(confirm or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/backtest")
    def api_backtest_get(request: Request) -> dict:
        return {"report": services(request).last_backtest()}

    @app.post("/api/backtest")
    def api_backtest_run(request: Request) -> dict:
        try:
            return services(request).run_backtest()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/evaluations/latest")
    def api_evaluation_latest(request: Request) -> dict:
        return {"report": services(request).last_evaluation()}

    @app.post("/api/evaluations/run")
    def api_evaluation_run(request: Request) -> dict:
        return services(request).run_evaluation()

    @app.post("/api/replay/run")
    def api_replay_run(request: Request) -> dict:
        try:
            return services(request).run_provider_replay()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/reconciliation")
    def api_reconciliation(request: Request) -> dict:
        return services(request).paper.reconcile()

    @app.get("/api/export.json", include_in_schema=False)
    def api_export_json(request: Request) -> Response:
        import json

        payload = json.dumps(services(request).export_json(), ensure_ascii=False, indent=2)
        return Response(
            content=payload,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="memescope-export.json"'},
        )

    @app.get("/api/export.csv", include_in_schema=False)
    def api_export_csv(request: Request) -> Response:
        return Response(
            content=services(request).export_csv(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="memescope-trades.csv"'},
        )

    @app.get("/api/tokens.csv", include_in_schema=False)
    def api_tokens_csv(request: Request) -> Response:
        return Response(
            content=services(request).export_tokens_csv(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="memescope-tokens.csv"'},
        )

    @app.get("/api/ledger.csv", include_in_schema=False)
    def api_ledger_csv(request: Request) -> Response:
        return Response(
            content=services(request).export_ledger_csv(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="memescope-ledger.csv"'},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    return app
