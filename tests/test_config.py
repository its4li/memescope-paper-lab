from __future__ import annotations

import pytest
from pydantic import ValidationError

from memescope.config import Config, DexScreenerConfig, GeckoTerminalConfig, load_config
from tests.helpers import raw_config


def test_demo_defaults_are_labelled_unvalidated():
    cfg = load_config(environ={})
    assert cfg.app.paper_trading_only is True
    assert cfg.paper.starting_balance_usd == 30.0
    assert cfg.paper.min_score == 65.0
    assert cfg.paper.stop_loss_pct == 14.0
    assert cfg.paper.max_open_positions == 1
    assert "unvalidated" in cfg.paper.notes.lower()
    assert "not recommendations" in cfg.paper.notes.lower()
    assert cfg.llm.enabled is False


def test_weights_must_sum_to_100():
    raw = raw_config()
    raw["scoring"]["weights"]["authorities"] += 1
    with pytest.raises(ValidationError, match="sum to 100"):
        Config.model_validate(raw)


def test_remote_bind_is_refused_even_with_explicit_opt_in():
    raw = raw_config()
    raw["app"]["bind_host"] = "0.0.0.0"
    raw["app"]["allow_remote_bind"] = False
    with pytest.raises(ValidationError, match="Remote binding is refused"):
        Config.model_validate(raw)

    raw["app"]["allow_remote_bind"] = True
    with pytest.raises(ValidationError, match="allow_remote_bind"):
        Config.model_validate(raw)

    raw["app"]["bind_host"] = "127.0.0.1"
    with pytest.raises(ValidationError, match="allow_remote_bind"):
        Config.model_validate(raw)


def test_unauthenticated_remote_app_cannot_start(config):
    from memescope.app import create_app

    config.app.bind_host = "0.0.0.0"
    config.app.allow_remote_bind = True
    with pytest.raises(ValueError, match="Remote binding is refused"):
        create_app(config, start_background=False)


def test_env_cannot_widen_binding():
    with pytest.raises(ValidationError):
        load_config(
            environ={
                "MEMESCOPE_ENV": "test",
                "MEMESCOPE_HOST": "0.0.0.0",
                "MEMESCOPE_ALLOW_REMOTE_BIND": "true",
            }
        )


def test_llm_cannot_be_enabled_in_mvp():
    raw = raw_config()
    raw["llm"]["enabled"] = True
    with pytest.raises(ValidationError):
        Config.model_validate(raw)


def test_live_provider_requires_explicit_enablement():
    raw = raw_config()
    raw["data_mode"] = "dexscreener"
    raw["dexscreener"] = {"enabled": False}
    with pytest.raises(ValidationError, match="requires dexscreener"):
        Config.model_validate(raw)


def test_unknown_critical_field_is_rejected():
    raw = raw_config()
    raw["scoring"]["critical_fields"].append("made_up_field")
    with pytest.raises(ValidationError, match="Unknown critical fields"):
        Config.model_validate(raw)


def test_extra_config_keys_are_rejected():
    raw = raw_config()
    raw["paper"]["live_trading"] = True
    with pytest.raises(ValidationError):
        Config.model_validate(raw)


def test_geckoterminal_mode_requires_explicit_enablement_and_respects_refresh():
    raw = raw_config()
    raw["data_mode"] = "geckoterminal"
    raw["geckoterminal"]["enabled"] = False
    with pytest.raises(ValidationError, match="requires geckoterminal.enabled"):
        Config.model_validate(raw)
    raw["geckoterminal"]["enabled"] = True
    cfg = Config.model_validate(raw)
    assert cfg.effective_scan_interval_seconds() == max(
        cfg.app.scan_interval_seconds, cfg.geckoterminal.refresh_seconds
    )
    assert cfg.effective_scan_interval_seconds() >= 120
    # Demo mode keeps the configured app interval unchanged.
    raw_demo = raw_config()
    assert Config.model_validate(raw_demo).effective_scan_interval_seconds() == raw_demo["app"]["scan_interval_seconds"]


def test_geckoterminal_request_budget_cannot_exceed_five_per_minute():
    raw = raw_config()
    raw["geckoterminal"]["enabled"] = True
    raw["geckoterminal"]["max_retries"] = 2
    raw["geckoterminal"]["ohlcv_pools_per_scan"] = 2
    with pytest.raises(ValidationError, match="Planned GeckoTerminal requests"):
        Config.model_validate(raw)


def test_env_override_cannot_enable_llm():
    with pytest.raises(ValidationError):
        load_config(
            environ={
                "MEMESCOPE_ENV": "test",
                "MEMESCOPE_LLM_ENABLED": "true",
            }
        )


def test_provider_base_url_accepts_documented_https_urls_and_preserves_paths():
    gecko = GeckoTerminalConfig(enabled=True, base_url="https://api.geckoterminal.com/api/v2")
    assert gecko.base_url == "https://api.geckoterminal.com/api/v2"
    assert GeckoTerminalConfig(enabled=True, base_url="https://api.geckoterminal.com/api/v2/").base_url == (
        "https://api.geckoterminal.com/api/v2"
    )
    assert GeckoTerminalConfig(enabled=True).base_url == "https://api.geckoterminal.com/api/v2"

    dex = DexScreenerConfig(base_url="https://api.dexscreener.com")
    assert dex.base_url == "https://api.dexscreener.com"
    assert DexScreenerConfig(base_url="https://api.dexscreener.com/").base_url == "https://api.dexscreener.com"
    # Legitimate documented base paths are preserved.
    assert GeckoTerminalConfig(base_url="https://example.com/gecko/v2").base_url == "https://example.com/gecko/v2"


def test_provider_base_url_rejects_credentials_and_reports_safe_error():
    secret = "s3cret-pass"
    for model in (GeckoTerminalConfig, DexScreenerConfig):
        with pytest.raises(ValidationError) as exc:
            model(base_url=f"https://user:{secret}@api.example.com/api/v2")
        assert "userinfo" in str(exc.value)
        assert secret not in str(exc.value)
        assert all(secret not in str(item.get("msg", "")) for item in exc.value.errors())


def test_provider_base_url_rejects_malformed_missing_host_and_non_https_urls():
    for url in (
        "http://api.geckoterminal.com/api/v2",
        "ftp://api.geckoterminal.com/api/v2",
        "not-a-url",
    ):
        with pytest.raises(ValidationError, match="https"):
            GeckoTerminalConfig(base_url=url)

    for url in (
        "https://",
        "https:///api/v2",
    ):
        with pytest.raises(ValidationError, match="hostname"):
            GeckoTerminalConfig(base_url=url)

    for url in (
        "https://api.geckoterminal.com:not-a-port/api/v2",
        "https://[::1/api/v2",
        "https://api gecko.com/api/v2",
        "https://api.geckoterminal.com\\@evil.example/api/v2",
    ):
        with pytest.raises(ValidationError):
            GeckoTerminalConfig(base_url=url)

    secret = "query-secret"
    with pytest.raises(ValidationError, match="query or fragment") as exc:
        GeckoTerminalConfig(base_url=f"https://api.geckoterminal.com/api/v2?key={secret}")
    assert secret not in str(exc.value)
    with pytest.raises(ValidationError, match="query or fragment") as exc2:
        GeckoTerminalConfig(base_url=f"https://api.geckoterminal.com/api/v2#{secret}")
    assert secret not in str(exc2.value)

    with pytest.raises(ValidationError, match="valid hostname"):
        GeckoTerminalConfig(base_url="https://bad..host/api/v2")
    with pytest.raises(ValidationError, match="valid hostname"):
        GeckoTerminalConfig(base_url="https://-bad.example/api/v2")


def test_env_base_url_validation_does_not_expose_credentials():
    secret = "env-secret"
    with pytest.raises(ValidationError) as exc:
        load_config(
            environ={
                "MEMESCOPE_ENV": "test",
                "MEMESCOPE_GECKOTERMINAL_BASE_URL": f"https://user:{secret}@api.geckoterminal.com/api/v2",
            }
        )
    assert secret not in str(exc.value)


def test_providers_reject_mutated_credential_base_url_before_building_requests():
    from memescope.providers.dexscreener import DexScreenerReadOnlyProvider
    from memescope.providers.geckoterminal import GeckoTerminalReadOnlyProvider

    secret = "direct-secret"
    with pytest.raises(ValueError, match="userinfo") as exc:
        DexScreenerReadOnlyProvider(
            base_url=f"https://user:{secret}@api.dexscreener.com",
            timeout_seconds=3.0,
            search_queries=["SOL/USDC"],
            chains=["solana"],
        )
    assert secret not in str(exc.value)

    cfg = GeckoTerminalConfig(enabled=True)
    cfg.base_url = f"https://user:{secret}@api.geckoterminal.com/api/v2"
    with pytest.raises(ValueError, match="userinfo") as exc2:
        GeckoTerminalReadOnlyProvider(cfg)
    assert secret not in str(exc2.value)
