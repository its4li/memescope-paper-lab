from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from memescope.config import Config, load_config, resolve_database_path
from memescope.db import Database
from memescope.models import ensure_utc, to_iso, utcnow
from memescope.paper import PaperEngine
from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider
from memescope.providers.quote import ReadOnlyQuoteProvider
from memescope.risk import RiskEngine
from memescope.scanner import Scanner
from memescope.smoke import SMOKE_COVERAGE_LIVE, SMOKE_COVERAGE_SYNTHETIC, redact_error

MAX_BOUNDED_SCANS = 100


class BoundedCollector:
    """Manually started, finite forward-paper observation runner.

    Each scan goes through the existing Scanner: rate reservation, provider write,
    raw response/provenance storage, immutable first_seen_at, risk assessment, and
    the paper-only workflow. No daemon or background task is created here.
    """

    def __init__(
        self,
        *,
        scanner: Scanner,
        max_scans: int,
        interval_seconds: int,
        now_fn: Callable[[], datetime] = utcnow,
    ):
        if not 1 <= int(max_scans) <= MAX_BOUNDED_SCANS:
            raise ValueError(f"max_scans must be between 1 and {MAX_BOUNDED_SCANS}")
        if int(interval_seconds) < 0:
            raise ValueError("interval_seconds cannot be negative")
        self.scanner = scanner
        self.max_scans = int(max_scans)
        self.interval_seconds = int(interval_seconds)
        self.now_fn = now_fn

    async def _wait_for_next_scan(self, stop_event: asyncio.Event | None) -> None:
        if self.interval_seconds <= 0:
            await asyncio.sleep(0)
            return
        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(self.interval_seconds))
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(float(self.interval_seconds))

    async def run(self, stop_event: asyncio.Event | None = None) -> dict[str, Any]:
        scans: list[dict[str, Any]] = []
        stopped_early = False
        data_label = "SYNTHETIC_FIXTURE" if self.scanner.provider.synthetic else "LIVE_PROVIDER_DATA"
        for index in range(self.max_scans):
            if stop_event is not None and stop_event.is_set():
                stopped_early = True
                break
            scan_time = ensure_utc(self.now_fn())
            outcome = await self.scanner.run_scan(trigger="collect", now=scan_time)
            record = {
                "scan_number": index + 1,
                "scan_id": outcome.scan_id,
                "status": outcome.status,
                "data_label": "SYNTHETIC_FIXTURE" if outcome.synthetic else "LIVE_PROVIDER_DATA",
                "synthetic": bool(outcome.synthetic),
                "provider": outcome.provider,
                "chain": "solana",
                "started_at": outcome.started_at,
                "finished_at": outcome.finished_at,
                "tokens_seen": outcome.tokens_seen,
                "passed": outcome.passed,
                "held": outcome.held,
                "rejected": outcome.rejected,
                "errors": [redact_error(item) for item in (outcome.errors or [])],
                "paper_results_count": len(outcome.paper_results or []),
                "coverage": outcome.coverage if isinstance(getattr(outcome, "coverage", None), dict) else {},
            }
            scans.append(record)
            if index == self.max_scans - 1:
                break
            await self._wait_for_next_scan(stop_event)
        if stop_event is not None and stop_event.is_set() and len(scans) < self.max_scans:
            stopped_early = True
        first_at = scans[0]["started_at"] if scans else None
        last_at = scans[-1]["finished_at"] if scans else None
        return {
            "status": "STOPPED_EARLY" if stopped_early else "COMPLETED",
            "mode": "BOUNDED_FORWARD_PAPER_COLLECTION",
            "scope": "MANUALLY_STARTED_BOUNDED_COLLECTION",
            "paper_trading_only": True,
            "data_label": data_label,
            "synthetic": bool(self.scanner.provider.synthetic),
            "provider": self.scanner.provider.name,
            "chain": "solana",
            "started_at": first_at,
            "finished_at": last_at,
            "scans_requested": self.max_scans,
            "scans_attempted": len(scans),
            "scans_completed": sum(1 for item in scans if item["status"] == "COMPLETED"),
            "scans_partial": sum(
                1
                for item in scans
                if item["status"] in {"COMPLETED_PARTIAL", "COMPLETED_PARTIAL_WITH_ERRORS"}
            ),
            "scans_with_errors": sum(
                1
                for item in scans
                if item["errors"] or item["status"] == "COMPLETED_PARTIAL_WITH_ERRORS"
            ),
            "scans_failed": sum(1 for item in scans if item["status"] == "FAILED"),
            "stopped_early": stopped_early,
            "interval_seconds": self.interval_seconds,
            "coverage_note": (
                SMOKE_COVERAGE_SYNTHETIC
                if self.scanner.provider.synthetic
                else SMOKE_COVERAGE_LIVE
            ),
            "scans": scans,
        }


def _install_stop_handlers(
    loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event
) -> list[tuple[str, Any, Any]]:
    installed: list[tuple[str, Any, Any]] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed.append(("loop", sig, None))
            continue
        except (NotImplementedError, RuntimeError):
            pass
        try:
            previous = signal.getsignal(sig)
            signal.signal(sig, lambda *_args: loop.call_soon_threadsafe(stop_event.set))
            installed.append(("signal", sig, previous))
        except (ValueError, OSError):
            continue
    return installed


def _remove_stop_handlers(
    loop: asyncio.AbstractEventLoop, installed: list[tuple[str, Any, Any]]
) -> None:
    for kind, sig, previous in installed:
        try:
            if kind == "loop" and hasattr(loop, "remove_signal_handler"):
                loop.remove_signal_handler(sig)
            elif kind == "signal" and previous is not None:
                signal.signal(sig, previous)
        except (ValueError, OSError):
            pass


async def _run_with_signals(collector: BoundedCollector) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    installed = _install_stop_handlers(loop, stop_event)
    try:
        return await collector.run(stop_event=stop_event)
    finally:
        _remove_stop_handlers(loop, installed)


def build_live_scanner(config: Config, *, db_path: str | None = None) -> Scanner:
    config.ensure_safe_mode()
    if config.data_mode != "geckoterminal" or not config.geckoterminal.enabled:
        raise ValueError(
            "Live collection requires data_mode=geckoterminal and geckoterminal.enabled=true"
        )
    path = db_path or config.app.database_path
    db = Database(path)
    provider = GeckoTerminalReadOnlyProvider(config.geckoterminal)
    live_paper_enabled = bool(getattr(config, "live_paper", None) and config.live_paper.enabled)
    quote_source = None
    if live_paper_enabled and config.quote.enabled:
        quote_source = ReadOnlyQuoteProvider(config.quote)
    paper = PaperEngine(
        db,
        config,
        quote_source=quote_source,
        require_live_quotes=live_paper_enabled,
    )
    paper.ensure_portfolio(utcnow())
    risk = RiskEngine(config)
    return Scanner(db=db, config=config, provider=provider, risk=risk, paper=paper)


def _collection_exit_code(result: dict[str, Any]) -> int:
    has_scan_issue = (
        result["scans_partial"] > 0
        or result["scans_with_errors"] > 0
        or result["scans_failed"] > 0
    )
    has_completed_work = result["scans_completed"] > 0 or bool(result["stopped_early"])
    return 0 if has_completed_work and not has_scan_issue else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manually started bounded read-only forward paper-data collection (no live trading)"
    )
    parser.add_argument(
        "--scans",
        type=int,
        default=3,
        help=f"Maximum number of scans (1-{MAX_BOUNDED_SCANS}); default 3",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Seconds between scans; can only lengthen the configured conservative cadence",
    )
    parser.add_argument("--db", default=None, help="Optional SQLite database path override")
    parser.add_argument(
        "--live-data",
        action="store_true",
        help="Explicitly use live read-only public GeckoTerminal data",
    )
    parser.add_argument(
        "--paper",
        action="store_true",
        help="Explicitly simulate paper-only trading (no wallet or real orders)",
    )
    parser.add_argument(
        "--quote",
        action="store_true",
        help="Enable the optional keyless read-only order quote source for paper sizing",
    )
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.scans <= MAX_BOUNDED_SCANS:
            raise ValueError(f"--scans must be between 1 and {MAX_BOUNDED_SCANS}")
        if bool(args.live_data) != bool(args.paper):
            raise ValueError("--live-data and --paper must be used together")
        config = load_config()
        if args.db:
            config.app.database_path = str(resolve_database_path(Path(args.db).expanduser()))
        if args.live_data and args.paper:
            config.data_mode = "geckoterminal"
            config.geckoterminal.enabled = True
            config.live_paper.enabled = True
        if args.quote:
            config.quote.enabled = True
        config.ensure_safe_mode()
        if config.data_mode != "geckoterminal" or not config.geckoterminal.enabled:
            raise ValueError(
                "Live collection requires data_mode=geckoterminal and geckoterminal.enabled=true"
            )
        interval = int(config.effective_scan_interval_seconds())
        if args.interval is not None:
            if args.interval < 0:
                raise ValueError("--interval cannot be negative")
            interval = max(interval, int(args.interval))
        scanner = build_live_scanner(config)
        if config.live_paper.enabled:
            print(config.live_paper.banner)
        collector = BoundedCollector(
            scanner=scanner,
            max_scans=args.scans,
            interval_seconds=interval,
        )
        result = asyncio.run(_run_with_signals(collector))
    except KeyboardInterrupt:
        print(
            json.dumps(
                {
                    "status": "STOPPED_EARLY",
                    "mode": "BOUNDED_FORWARD_PAPER_COLLECTION",
                    "paper_trading_only": True,
                    "stopped_early": True,
                    "note": "Interrupted before completion; any in-flight scan lease is released by the scanner.",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return 0
    except Exception as exc:
        payload = {
            "status": "FAILED",
            "mode": "BOUNDED_FORWARD_PAPER_COLLECTION",
            "paper_trading_only": True,
            "data_label": None,
            "errors": [redact_error(f"{type(exc).__name__}: {exc}")],
        }
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return _collection_exit_code(result)


if __name__ == "__main__":
    sys.exit(main())
