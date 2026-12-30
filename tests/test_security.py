from __future__ import annotations

import ast
from pathlib import Path

from memescope.app import create_app


PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "memescope"
SOURCE_FILES = sorted(PACKAGE_ROOT.rglob("*.py"))

FORBIDDEN_MODULES = {
    "solana",
    "solders",
    "web3",
    "eth_account",
    "bitcoinlib",
    "ccxt",
    "binance",
    "telegram",
    "python_telegram_bot",
    "subprocess",
    "socket",
}

FORBIDDEN_CALL_NAMES = {
    "send_transaction",
    "send_raw_transaction",
    "send_signed_transaction",
    "sign_transaction",
    "sign_and_send_transaction",
    "sign_message",
    "sign_all_transactions",
    "send_and_confirm_transaction",
    "broadcast_transaction",
    "connect_wallet",
    "confirm_transaction",
    "place_order",
    "create_order",
    "submit_order",
    "withdraw",
    "deposit",
    "transfer",
    "swap",
    "execute_trade",
}

FORBIDDEN_SUBSTRINGS = (
    "private_key",
    "privatekey",
    "seed_phrase",
    "seedphrase",
    "mnemonic",
    "secret_key",
    "solana.rpc",
    "solana_rpc",
    "jupiter",
    "raydium_sdk",
    "pump.fun",
    "walletconnect",
    "keypair",
    "broadcast",
    "send_transaction",
    "sign_transaction",
    "sign_and_send",
    "connect_wallet",
    "/swap",
    "swap_route",
)


def iter_nodes():
    for path in SOURCE_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        yield path, tree


def test_no_blockchain_or_exchange_sdks_are_imported():
    offences = []
    for path, tree in iter_nodes():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in FORBIDDEN_MODULES:
                        offences.append(f"{path.name}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in FORBIDDEN_MODULES:
                    offences.append(f"{path.name}:{node.lineno} imports from {node.module}")
    assert offences == [], offences


def test_no_order_or_transaction_submission_calls_exist():
    offences = []
    for path, tree in iter_nodes():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = ""
                if isinstance(node.func, ast.Name):
                    name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                if name.lower() in FORBIDDEN_CALL_NAMES:
                    offences.append(f"{path.name}:{node.lineno} calls {name}")
    assert offences == [], offences


def forbidden_substring_offences(paths) -> list[str]:
    offences = []
    for path in paths:
        if path.name == "test_security.py":
            continue
        text = path.read_text(encoding="utf-8").lower()
        for needle in FORBIDDEN_SUBSTRINGS:
            if needle in text:
                offences.append(f"{path.name}: {needle}")
    return offences


def test_source_contains_no_credentials_or_trading_endpoints():
    offences = forbidden_substring_offences(SOURCE_FILES)
    assert offences == [], offences


def test_rpc_security_guard_remains_active(tmp_path):
    assert "solana_rpc" in FORBIDDEN_SUBSTRINGS
    assert "solana.rpc" in FORBIDDEN_SUBSTRINGS
    sample = tmp_path / "bad_rpc_namespace.py"
    sample.write_text('RPC_NAMESPACE = "solana_rpc"\n', encoding="utf-8")
    offences = forbidden_substring_offences([sample])
    assert any("solana_rpc" in item for item in offences), offences
    assert forbidden_substring_offences(SOURCE_FILES) == []


def test_mint_authority_rpc_uses_guarded_namespace_and_safe_fields(config):
    from memescope.config import Config, MintAuthorityRpcConfig

    assert "mint_authority_rpc" in Config.model_fields
    assert "solana_rpc" not in Config.model_fields
    assert set(MintAuthorityRpcConfig.model_fields) == {
        "enabled",
        "url",
        "timeout_seconds",
        "holder_concentration_enabled",
        "holder_max_mints_per_scan",
    }
    forbidden = (
        "key",
        "secret",
        "token",
        "password",
        "credential",
        "auth",
        "header",
        "wallet",
        "bearer",
    )
    assert not any(
        word in field.lower()
        for field in MintAuthorityRpcConfig.model_fields
        for word in forbidden
    ), list(MintAuthorityRpcConfig.model_fields)
    assert config.mint_authority_rpc.enabled is False
    assert config.mint_authority_rpc.url == ""
    assert config.mint_authority_rpc.holder_concentration_enabled is False


def test_mint_authority_rpc_url_rejects_unsafe_patterns_without_echoing_secret():
    import pytest
    from pydantic import ValidationError

    from memescope.config import MintAuthorityRpcConfig

    secret = "SUPERSECRETRPCVALUE123"
    unsafe = (
        f"https://user:{secret}@rpc.example.invalid",
        f"https://rpc.example.invalid/v1/path?token={secret}",
        f"https://rpc.example.invalid/v1/path#{secret}",
        f"https://{secret}.bad..host/v1/path",
        f"https://{secret}.example.invalid:not-a-port/v1/path",
    )
    for url in unsafe:
        with pytest.raises(ValidationError) as exc_info:
            MintAuthorityRpcConfig(enabled=True, url=url)
        assert secret not in str(exc_info.value)


def test_no_put_or_delete_routes_are_registered(config):
    app = create_app(config, start_background=False)
    methods = set()
    for route in app.routes:
        methods.update(getattr(route, "methods", set()) or set())
    assert "PUT" not in methods
    assert "PATCH" not in methods
    assert "DELETE" not in methods

    paths = {getattr(route, "path", "") for route in app.routes}
    for path in paths:
        lowered = path.lower()
        assert "live" not in lowered
        assert "wallet" not in lowered
        assert "order" not in lowered or "paper" in lowered or lowered.endswith("/orders") is False


def test_only_paper_code_can_change_cash_balance(config):
    app = create_app(config, start_background=False)
    routes = {getattr(route, "path", "") for route in app.routes}
    assert "/api/paper/close" in routes
    assert all("trade" not in path for path in routes)
    assert all("buy" not in path for path in routes)
    assert all("sell" not in path for path in routes)


def test_default_binding_is_loopback(config):
    assert config.app.bind_host in {"127.0.0.1", "localhost", "::1"}
    assert config.app.allow_remote_bind is False


def test_provider_configs_introduce_no_wallet_or_credential_fields():
    from memescope.config import DexScreenerConfig, GeckoTerminalConfig, QuoteConfig

    forbidden = ("key", "secret", "wallet", "password", "credential", "seed", "mnemonic")
    for model in (GeckoTerminalConfig, DexScreenerConfig, QuoteConfig):
        fields = list(model.model_fields)
        assert not any(word in field.lower() for field in fields for word in forbidden), fields
    assert "private_key" not in " ".join(GeckoTerminalConfig.model_fields).lower()


def test_live_paper_and_quote_defaults_are_offline_and_paper_only(config):
    from memescope.config import QuoteConfig

    assert config.live_paper.enabled is False
    assert config.live_paper.paper_only is True
    assert config.live_paper.require_order_quotes is True
    assert config.quote.enabled is False
    assert config.quote.max_requests_per_minute <= 30
    assert QuoteConfig().min_interval_seconds >= 2.0
    assert "LIVE" in config.live_paper.banner
    assert "PAPER" in config.live_paper.banner


def test_buy_sell_path_cannot_sign_or_broadcast():
    for needle in ("broadcast", "keypair", "send_transaction", "sign_transaction", "connect_wallet"):
        assert needle in FORBIDDEN_SUBSTRINGS
    assert forbidden_substring_offences(SOURCE_FILES) == []
    for module_name in ("paper.py", "providers/quote.py", "live.py", "collect.py"):
        source = (PACKAGE_ROOT / module_name).read_text(encoding="utf-8").lower()
        for needle in ("broadcast", "keypair", "send_transaction", "sign_transaction", "connect_wallet"):
            assert needle not in source, (module_name, needle)


def test_llm_cannot_trade_or_alter_limits(config):
    assert config.llm.enabled is False
    assert config.llm.cannot_trade is True
    assert config.llm.cannot_modify_risk_limits is True
    assert config.llm.requires_separate_api_key is True
    assert not hasattr(config.llm, "api_key")


def test_paper_only_flag_is_literal(config):
    assert config.app.paper_trading_only is True
    assert config.ensure_safe_mode() is None


def test_unauthenticated_remote_mode_cannot_be_constructed(config):
    import pytest

    from memescope.app import create_app
    from memescope.config import Config

    config.app.bind_host = "0.0.0.0"
    config.app.allow_remote_bind = True
    with pytest.raises(ValueError, match="Remote binding is refused"):
        create_app(config, start_background=False)

    payload = config.model_dump()
    payload["app"]["bind_host"] = "0.0.0.0"
    payload["app"]["allow_remote_bind"] = True
    with pytest.raises(ValueError):
        Config.model_validate(payload)


def test_no_authentication_shim_was_added(config):
    """Remote binding is refused outright; no homemade auth layer exists in the routes."""

    app = create_app(config, start_background=False)
    route_paths = [getattr(route, "path", "") for route in app.routes]
    assert not any(
        word in path.lower()
        for path in route_paths
        for word in ("login", "logout", "auth", "session", "bearer", "csrf")
    )
