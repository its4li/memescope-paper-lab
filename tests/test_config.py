from __future__ import annotations

import pytest
from pydantic import ValidationError

from memescope.config import Config, load_config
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


def test_env_override_cannot_enable_llm():
    with pytest.raises(ValidationError):
        load_config(
            environ={
                "MEMESCOPE_ENV": "test",
                "MEMESCOPE_LLM_ENABLED": "true",
            }
        )
