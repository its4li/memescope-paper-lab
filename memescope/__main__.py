from __future__ import annotations

import argparse
import sys
import webbrowser
from threading import Timer

import uvicorn

from memescope.app import create_app
from memescope.config import load_config


def main() -> int:
    parser = argparse.ArgumentParser(description="MemeScope Paper Lab (paper trading only)")
    parser.add_argument("--host", default=None, help="Override bind host")
    parser.add_argument("--port", type=int, default=None, help="Override bind port")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the local dashboard")
    args = parser.parse_args()

    config = load_config()
    if args.host:
        config.app.bind_host = args.host
    if args.port is not None and not 1 <= args.port <= 65535:
        print("Port must be between 1 and 65535", file=sys.stderr)
        return 2
    if args.port:
        config.app.bind_port = args.port
    config.ensure_safe_mode()
    if config.app.bind_host not in {"127.0.0.1", "localhost", "::1"}:
        print(
            "Refusing to start: remote binding is disabled because this app has no authentication.",
            file=sys.stderr,
        )
        return 2

    app = create_app(config)
    url = f"http://{config.app.bind_host}:{config.app.bind_port}/"
    if not args.no_browser:
        Timer(1.0, lambda: webbrowser.open(url)).start()
    print(f"MemeScope Paper Lab (PAPER ONLY) at {url}")
    print(f"Data mode: {config.data_mode}; demo data is synthetic when enabled.")
    if config.live_paper.enabled:
        print(config.live_paper.banner)
    uvicorn.run(app, host=config.app.bind_host, port=config.app.bind_port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
