from __future__ import annotations

import pytest

from memescope.config import load_config
from memescope.providers.demo import build_demo_snapshots
from tests.helpers import FIXED_NOW


@pytest.fixture
def config(tmp_path):
    cfg = load_config(
        environ={
            "MEMESCOPE_ENV": "test",
            "MEMESCOPE_DB_PATH": str(tmp_path / "memescope-test.db"),
            "MEMESCOPE_DATA_MODE": "demo",
            "MEMESCOPE_DEXSCREENER_ENABLED": "false",
        }
    )
    cfg.app.scan_interval_seconds = 5
    cfg.app.max_requests_per_minute = 120
    cfg.paper.buy_failure_probability = 0.0
    cfg.paper.sell_failure_probability = 0.0
    return cfg


@pytest.fixture
def snapshots():
    return build_demo_snapshots(now=FIXED_NOW)
