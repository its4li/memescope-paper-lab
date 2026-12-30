from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_QUOTE_BASE_URL = "https://api.jup.ag/" + "swap/v2"
LIVE_PAPER_BANNER = "LIVE READ-ONLY MARKET DATA - PAPER TRADING SIMULATED ONLY"
_HOSTNAME_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _valid_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253:
        return False
    candidate = hostname[:-1] if hostname.endswith(".") else hostname
    if not candidate:
        return False
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    return all(_HOSTNAME_LABEL_RE.fullmatch(label) for label in candidate.split("."))


def _validate_https_base_url(value: str) -> str:
    """Validate a public base URL without ever echoing userinfo in errors."""

    if not isinstance(value, str):
        raise ValueError("base_url must be an https URL")
    raw = value.strip()
    if not raw or len(raw) > 200:
        raise ValueError("base_url must be an https URL no longer than 200 characters")
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F or char == "\\" for char in raw):
        raise ValueError("base_url must be a well-formed https URL")
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise ValueError("base_url must be a well-formed https URL") from None
    if parsed.scheme.lower() != "https":
        raise ValueError("base_url must be an https URL")
    if not parsed.netloc or not hostname:
        raise ValueError("base_url must include a valid hostname")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("base_url must not include username or password (userinfo)")
    if not _valid_hostname(hostname):
        raise ValueError("base_url must include a valid hostname")
    if parsed.query or parsed.fragment or "?" in raw or "#" in raw:
        raise ValueError("base_url must not include query or fragment")
    if ".." in [segment for segment in parsed.path.split("/")]:
        raise ValueError("base_url path must not contain '..'")
    return raw.rstrip("/")


KNOWN_RISK_FIELDS = {
    "price_usd",
    "liquidity_usd",
    "volume_24h_usd",
    "pair_created_at",
    "mint_authority",
    "freeze_authority",
    "lp_lock_verifiable",
    "lp_locked_usd",
    "lp_burned_usd",
    "top10_holder_pct",
    "unique_wallets",
    "estimated_price_impact_pct",
    "buys_24h",
    "sells_24h",
    "wash_trade_repeat_ratio",
    "unique_traders_h24",
    "base_token_decimals",
}


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = "MemeScope Paper Lab"
    environment: Literal["local", "test"] = "local"
    paper_trading_only: Literal[True] = True
    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default=8000, ge=1, le=65535)
    database_path: str = "data/memescope.db"
    allow_remote_bind: bool = False
    utc_timestamps: Literal[True] = True
    ui_locale: str = "fa-IR"
    max_tokens_per_scan: int = Field(default=12, ge=1, le=50)
    max_queue_size: int = Field(default=200, ge=1, le=5000)
    scan_interval_seconds: int = Field(default=60, ge=5, le=86400)
    max_requests_per_minute: int = Field(default=30, ge=1, le=300)
    stale_after_seconds: int = Field(default=120, ge=5, le=3600)
    demo_mode_label: str = "SYNTHETIC DEMO DATA"

    @model_validator(mode="after")
    def validate_binding(self) -> "AppConfig":
        if self.bind_host not in LOOPBACK_HOSTS or self.allow_remote_bind:
            raise ValueError(
                "Remote binding is refused: this app has no authentication and is paper-only. "
                f"Non-loopback hosts and allow_remote_bind=true are both disabled; use {sorted(LOOPBACK_HOSTS)}."
            )
        return self


class PaperConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    starting_balance_usd: float = Field(default=30.0, gt=0, le=1_000_000)
    max_open_positions: Literal[1] = 1
    min_score: float = Field(default=65.0, ge=0, le=100)
    stop_loss_pct: float = Field(default=14.0, gt=0, lt=99)
    take_profit_pct: float = Field(default=35.0, gt=0, le=1000)
    max_position_pct_of_cash: float = Field(default=20.0, gt=0, le=100)
    max_position_pct_of_liquidity: float = Field(default=0.5, gt=0, le=5)
    taker_fee_bps: float = Field(default=100.0, ge=0, le=5000)
    slippage_bps: float = Field(default=75.0, ge=0, le=5000)
    latency_ms: int = Field(default=1200, ge=0, le=600_000)
    max_slippage_pct: float = Field(default=3.0, gt=0, le=100)
    allow_partial_fills: bool = True
    partial_fill_ratio: float = Field(default=0.65, gt=0, lt=1)
    sell_failure_probability: float = Field(default=0.0, ge=0, le=1)
    buy_failure_probability: float = Field(default=0.0, ge=0, le=1)
    cooldown_seconds: int = Field(default=1800, ge=0, le=604800)
    notes: str = "Unvalidated demo values, not recommendations."

    @model_validator(mode="after")
    def validate_limits(self) -> "PaperConfig":
        min_order = max(0.5, self.starting_balance_usd * 0.01)
        max_order = self.starting_balance_usd * self.max_position_pct_of_cash / 100
        if self.starting_balance_usd < min_order:
            raise ValueError("starting_balance_usd is too small for a safe simulated order")
        if max_order <= 0:
            raise ValueError("max_position_pct_of_cash must permit a positive order")
        if self.slippage_bps / 100 > self.max_slippage_pct:
            raise ValueError("slippage_bps exceeds max_slippage_pct")
        return self


class ScoringConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    weights: dict[str, float]
    minimum_liquidity_usd: float = Field(default=15000, ge=0)
    maximum_price_impact_pct: float = Field(default=4.0, gt=0, le=100)
    minimum_pair_age_seconds: int = Field(default=300, ge=0)
    maximum_pair_age_seconds: int = Field(default=86400, gt=0)
    maximum_top10_holder_pct: float = Field(default=35.0, gt=0, le=100)
    maximum_single_holder_pct: float = Field(default=12.0, gt=0, le=100)
    minimum_buy_sell_ratio: float = Field(default=0.45, gt=0)
    maximum_buy_sell_ratio: float = Field(default=2.5, gt=0)
    minimum_unique_wallets: int = Field(default=25, ge=0)
    minimum_wallet_txn_ratio: float = Field(default=0.4, gt=0, le=1)
    maximum_volume_to_liquidity_ratio: float = Field(default=12.0, gt=0)
    wash_trade_repeat_ratio: float = Field(default=0.65, ge=0, le=1)
    max_dev_wallet_history: int = Field(default=0, ge=0)
    critical_fields: list[str]
    fail_closed_reason_codes: list[str] = Field(default_factory=list)

    @field_validator("weights")
    @classmethod
    def validate_weights(cls, value: dict[str, float]) -> dict[str, float]:
        required = {
            "authorities",
            "liquidity_lock",
            "holder_concentration",
            "pool_depth_impact",
            "pair_age",
            "buy_sell_balance",
            "unique_wallets",
            "wash_volume",
            "developer_history",
        }
        if set(value) != required:
            raise ValueError(f"scoring.weights keys must be exactly: {sorted(required)}")
        if any(float(v) < 0 for v in value.values()):
            raise ValueError("scoring weights cannot be negative")
        if abs(sum(float(v) for v in value.values()) - 100.0) > 1e-6:
            raise ValueError("scoring weights must sum to 100")
        return value

    @field_validator("critical_fields")
    @classmethod
    def validate_critical_fields(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - KNOWN_RISK_FIELDS)
        if unknown:
            raise ValueError(f"Unknown critical fields: {unknown}")
        if len(value) != len(set(value)):
            raise ValueError("critical_fields contains duplicates")
        return value

    @model_validator(mode="after")
    def validate_thresholds(self) -> "ScoringConfig":
        if self.maximum_pair_age_seconds <= self.minimum_pair_age_seconds:
            raise ValueError("maximum_pair_age_seconds must exceed minimum_pair_age_seconds")
        if self.maximum_buy_sell_ratio <= self.minimum_buy_sell_ratio:
            raise ValueError("maximum_buy_sell_ratio must exceed minimum_buy_sell_ratio")
        return self


class BacktestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    initial_balance_usd: float = Field(default=30.0, gt=0, le=1_000_000)
    require_timestamped_history: Literal[True] = True
    strict_timestamp_order: Literal[True] = True
    max_bars_per_token: int = Field(default=500, ge=10, le=10000)
    notes: str = ""


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: Literal[False] = False
    purpose: Literal["explanation_only"] = "explanation_only"
    cannot_trade: Literal[True] = True
    cannot_modify_risk_limits: Literal[True] = True
    requires_separate_api_key: Literal[True] = True
    base_url: str = ""
    model: str = ""


class DexScreenerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    base_url: str = "https://api.dexscreener.com"
    timeout_seconds: float = Field(default=8.0, gt=0, le=60)
    max_requests_per_minute: int = Field(default=30, ge=1, le=300)
    search_queries: list[str] = Field(default_factory=lambda: ["SOL/USDC"])
    chains: list[str] = Field(default_factory=lambda: ["solana"])

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return _validate_https_base_url(value)


class GeckoTerminalConfig(BaseModel):
    """Keyless, read-only GeckoTerminal public API settings.

    Official docs (checked 2026): keyless endpoints share a dynamic IP-based pool of
    about 5 calls/minute and ask clients to back off exponentially on 429. We enforce
    a hard ceiling of 5 planned requests per minute, including bounded retry attempts.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    base_url: str = "https://api.geckoterminal.com/api/v2"
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    max_requests_per_minute: int = Field(default=5, ge=1, le=5)
    max_retries: int = Field(default=1, ge=0, le=2)
    retry_backoff_seconds: float = Field(default=1.0, ge=0, le=10)
    ohlcv_pools_per_scan: int = Field(default=1, ge=0, le=4)
    ohlcv_timeframe: Literal["minute", "hour", "day"] = "minute"
    ohlcv_aggregate: int = 5
    ohlcv_limit: int = Field(default=100, ge=1, le=1000)
    ohlcv_include_empty_intervals: bool = False
    max_pools_per_page: int = Field(default=20, ge=1, le=20)
    refresh_seconds: int = Field(default=120, ge=60, le=3600)
    page: Literal[1] = 1
    notes: str = ""

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return _validate_https_base_url(value)

    @model_validator(mode="after")
    def validate_geckoterminal_limits(self) -> "GeckoTerminalConfig":
        allowed_aggregates = {"day": {1}, "hour": {1, 4, 12}, "minute": {1, 5, 15}}
        if self.ohlcv_aggregate not in allowed_aggregates[self.ohlcv_timeframe]:
            raise ValueError(
                f"ohlcv_aggregate={self.ohlcv_aggregate} is not documented for timeframe={self.ohlcv_timeframe}"
            )
        planned = (1 + self.ohlcv_pools_per_scan) * (1 + self.max_retries)
        if planned > self.max_requests_per_minute:
            raise ValueError(
                "Planned GeckoTerminal requests including retries "
                f"({planned}/scan) exceed max_requests_per_minute={self.max_requests_per_minute}"
            )
        return self

    @property
    def planned_requests_per_fetch(self) -> int:
        return (1 + self.ohlcv_pools_per_scan) * (1 + self.max_retries)


class MintAuthorityRpcConfig(BaseModel):
    """Optional read-only Solana JSON-RPC getAccountInfo source for mint authorities.

    No endpoint is assumed: the URL must be supplied explicitly and RPC use
    requires ``enabled=true``. Only base-mint/freeze authority reads are made;
    no API key, auth header, or automatic retry is used. The raw URL stays in
    memory only; evidence and errors persist the fixed label ``configured_rpc``
    and rejected URLs never echo credentials in validation errors.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    url: str = ""
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    holder_concentration_enabled: bool = False
    holder_max_mints_per_scan: int = Field(default=12, ge=1, le=12)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            return ""
        return _validate_https_base_url(value)

    @model_validator(mode="after")
    def validate_explicit_endpoint(self) -> "MintAuthorityRpcConfig":
        if self.enabled and not self.url:
            raise ValueError(
                "mint_authority_rpc.enabled=true requires an explicit mint_authority_rpc.url"
            )
        if self.holder_concentration_enabled and not (self.enabled and self.url):
            raise ValueError(
                "holder_concentration_enabled=true requires enabled mint_authority_rpc and its explicit URL"
            )
        return self


# Type alias retained for callers that used the earlier class name.
SolanaRpcConfig = MintAuthorityRpcConfig


class QuoteConfig(BaseModel):
    """Optional keyless read-only order quote source for simulated paper sizing."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    base_url: str = DEFAULT_QUOTE_BASE_URL
    timeout_seconds: float = Field(default=8.0, gt=0, le=60)
    max_requests_per_minute: int = Field(default=30, ge=1, le=30)
    min_interval_seconds: float = Field(default=2.0, ge=0.0, le=60)
    max_quote_age_seconds: int = Field(default=30, ge=1, le=300)
    notes: str = (
        "Optional read-only quote source; keyless, single GET, no API key or auth header, "
        "no transaction submission. A quote is not an executed trade or guaranteed fill."
    )

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return _validate_https_base_url(value)


class BirdeyeHolderConfig(BaseModel):
    """Optional wallet-mode holder concentration evidence, disabled by default."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    max_requests_per_scan: Literal[0, 1] = 0
    monthly_compute_unit_budget: int = Field(default=0, ge=0, le=30_000)
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)

    @field_validator("api_key", mode="before")
    @classmethod
    def normalize_api_key(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def validate_budget(self) -> "BirdeyeHolderConfig":
        if self.enabled:
            if self.api_key is None or not self.api_key.get_secret_value().strip():
                raise ValueError("birdeye_holder.enabled=true requires MEMESCOPE_BIRDEYE_HOLDER_API_KEY")
            if self.max_requests_per_scan != 1:
                raise ValueError("enabled Birdeye Holder requires max_requests_per_scan=1")
            if self.monthly_compute_unit_budget < 30:
                raise ValueError("enabled Birdeye Holder requires a monthly budget of at least 30 CU")
        elif self.max_requests_per_scan != 0:
            raise ValueError("disabled Birdeye Holder must have max_requests_per_scan=0")
        return self


class LivePaperConfig(BaseModel):
    """Explicit live-data paper mode; default remains disabled/offline."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    paper_only: Literal[True] = True
    require_order_quotes: Literal[True] = True
    banner: str = LIVE_PAPER_BANNER
    notes: str = "Live read-only data may be enabled explicitly; fills and PnL remain simulated."


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    app: AppConfig
    paper: PaperConfig
    scoring: ScoringConfig
    backtest: BacktestConfig
    llm: LLMConfig
    dexscreener: DexScreenerConfig = Field(default_factory=DexScreenerConfig)
    geckoterminal: GeckoTerminalConfig = Field(default_factory=GeckoTerminalConfig)
    mint_authority_rpc: MintAuthorityRpcConfig = Field(default_factory=MintAuthorityRpcConfig)
    quote: QuoteConfig = Field(default_factory=QuoteConfig)
    birdeye_holder: BirdeyeHolderConfig = Field(default_factory=BirdeyeHolderConfig)
    live_paper: LivePaperConfig = Field(default_factory=LivePaperConfig)
    data_mode: Literal["demo", "dexscreener", "geckoterminal"] = "demo"
    config_path: str = ""

    @model_validator(mode="after")
    def validate_cross_section(self) -> "Config":
        if self.data_mode == "dexscreener" and not self.dexscreener.enabled:
            raise ValueError("data_mode=dexscreener requires dexscreener.enabled=true")
        if self.data_mode == "geckoterminal" and not self.geckoterminal.enabled:
            raise ValueError("data_mode=geckoterminal requires geckoterminal.enabled=true")
        return self

    def effective_scan_interval_seconds(self) -> int:
        """Background scan cadence, raised to respect provider refresh limits."""

        interval = int(self.app.scan_interval_seconds)
        if self.data_mode == "geckoterminal":
            interval = max(interval, int(self.geckoterminal.refresh_seconds))
        return interval

    def ensure_safe_mode(self) -> None:
        if self.app.paper_trading_only is not True:
            raise ValueError("Paper-only mode cannot be disabled")
        if self.app.bind_host not in LOOPBACK_HOSTS:
            raise ValueError(
                "Remote binding is refused: this app has no authentication and is paper-only. "
                "Bind to localhost only."
            )
        if self.app.allow_remote_bind:
            raise ValueError(
                "allow_remote_bind=true is refused: no authenticated access control exists in this MVP."
            )
        if self.llm.enabled is not False:
            raise ValueError("LLM adapter is disabled in this MVP")
        if self.data_mode == "dexscreener" and not self.dexscreener.enabled:
            raise ValueError("Live provider requested without explicit enablement")
        if self.data_mode == "geckoterminal" and not self.geckoterminal.enabled:
            raise ValueError("GeckoTerminal provider requested without explicit enablement")


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _locate_config(path_value: str | Path) -> Path:
    path = Path(path_value).expanduser()
    if path.is_absolute():
        return path
    cwd_candidate = Path.cwd() / path
    if cwd_candidate.exists():
        return cwd_candidate
    root_candidate = PROJECT_ROOT / path
    if root_candidate.exists():
        return root_candidate
    return cwd_candidate


def _load_dotenv(path: Path) -> dict[str, str]:
    """Read a small, non-executing .env file. Only MEMESCOPE_* keys are accepted."""

    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key.startswith("MEMESCOPE_") or not key.replace("_", "").isalnum():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def load_config(path: str | Path | None = None, environ: dict[str, str] | None = None) -> Config:
    if environ is None:
        env = dict(_load_dotenv(PROJECT_ROOT / ".env"))
        env.update(os.environ)
    else:
        env = dict(environ)
    chosen = path or env.get("MEMESCOPE_CONFIG_PATH", "config/demo.yaml")
    config_path = _locate_config(chosen).resolve()
    if not config_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    with config_path.open("r", encoding="utf-8") as handle:
        raw: Any = yaml.safe_load(handle) or {}
    if not isinstance(raw, dict):
        raise ValueError("Configuration root must be a mapping")

    data = dict(raw)
    app_raw = dict(data.get("app") or {})
    if "MEMESCOPE_HOST" in env:
        app_raw["bind_host"] = env["MEMESCOPE_HOST"].strip()
    if "MEMESCOPE_PORT" in env:
        app_raw["bind_port"] = int(env["MEMESCOPE_PORT"])
    if "MEMESCOPE_DB_PATH" in env:
        app_raw["database_path"] = env["MEMESCOPE_DB_PATH"].strip()
    if "MEMESCOPE_ALLOW_REMOTE_BIND" in env:
        app_raw["allow_remote_bind"] = _parse_bool(env["MEMESCOPE_ALLOW_REMOTE_BIND"])
    if "MEMESCOPE_ENV" in env:
        app_raw["environment"] = env["MEMESCOPE_ENV"].strip().lower()
    if "MEMESCOPE_MAX_QUEUE_SIZE" in env:
        app_raw["max_queue_size"] = int(env["MEMESCOPE_MAX_QUEUE_SIZE"])
    data["app"] = app_raw

    if "MEMESCOPE_DATA_MODE" in env:
        data["data_mode"] = env["MEMESCOPE_DATA_MODE"].strip().lower()

    dex_raw = dict(data.get("dexscreener") or {})
    if "MEMESCOPE_DEXSCREENER_ENABLED" in env:
        dex_raw["enabled"] = _parse_bool(env["MEMESCOPE_DEXSCREENER_ENABLED"])
    if "MEMESCOPE_DEXSCREENER_BASE_URL" in env:
        dex_raw["base_url"] = env["MEMESCOPE_DEXSCREENER_BASE_URL"].strip()
    if "MEMESCOPE_DEXSCREENER_TIMEOUT_SECONDS" in env:
        dex_raw["timeout_seconds"] = float(env["MEMESCOPE_DEXSCREENER_TIMEOUT_SECONDS"])
    if "MEMESCOPE_DEXSCREENER_MAX_REQUESTS_PER_MINUTE" in env:
        dex_raw["max_requests_per_minute"] = int(
            env["MEMESCOPE_DEXSCREENER_MAX_REQUESTS_PER_MINUTE"]
        )
    data["dexscreener"] = dex_raw

    gecko_raw = dict(data.get("geckoterminal") or {})
    if "MEMESCOPE_GECKOTERMINAL_ENABLED" in env:
        gecko_raw["enabled"] = _parse_bool(env["MEMESCOPE_GECKOTERMINAL_ENABLED"])
    if "MEMESCOPE_GECKOTERMINAL_BASE_URL" in env:
        gecko_raw["base_url"] = env["MEMESCOPE_GECKOTERMINAL_BASE_URL"].strip()
    if "MEMESCOPE_GECKOTERMINAL_TIMEOUT_SECONDS" in env:
        gecko_raw["timeout_seconds"] = float(env["MEMESCOPE_GECKOTERMINAL_TIMEOUT_SECONDS"])
    if "MEMESCOPE_GECKOTERMINAL_MAX_REQUESTS_PER_MINUTE" in env:
        gecko_raw["max_requests_per_minute"] = int(env["MEMESCOPE_GECKOTERMINAL_MAX_REQUESTS_PER_MINUTE"])
    if "MEMESCOPE_GECKOTERMINAL_MAX_RETRIES" in env:
        gecko_raw["max_retries"] = int(env["MEMESCOPE_GECKOTERMINAL_MAX_RETRIES"])
    if "MEMESCOPE_GECKOTERMINAL_RETRY_BACKOFF_SECONDS" in env:
        gecko_raw["retry_backoff_seconds"] = float(env["MEMESCOPE_GECKOTERMINAL_RETRY_BACKOFF_SECONDS"])
    if "MEMESCOPE_GECKOTERMINAL_OHLCV_POOLS_PER_SCAN" in env:
        gecko_raw["ohlcv_pools_per_scan"] = int(env["MEMESCOPE_GECKOTERMINAL_OHLCV_POOLS_PER_SCAN"])
    if "MEMESCOPE_GECKOTERMINAL_REFRESH_SECONDS" in env:
        gecko_raw["refresh_seconds"] = int(env["MEMESCOPE_GECKOTERMINAL_REFRESH_SECONDS"])
    data["geckoterminal"] = gecko_raw

    llm_raw = dict(data.get("llm") or {})
    if "MEMESCOPE_LLM_ENABLED" in env:
        llm_raw["enabled"] = _parse_bool(env["MEMESCOPE_LLM_ENABLED"])
    if "MEMESCOPE_LLM_BASE_URL" in env:
        llm_raw["base_url"] = env["MEMESCOPE_LLM_BASE_URL"].strip()
    if "MEMESCOPE_LLM_MODEL" in env:
        llm_raw["model"] = env["MEMESCOPE_LLM_MODEL"].strip()
    data["llm"] = llm_raw

    rpc_raw = dict(data.get("mint_authority_rpc") or {})
    if "MEMESCOPE_MINT_AUTHORITY_RPC_ENABLED" in env:
        rpc_raw["enabled"] = _parse_bool(env["MEMESCOPE_MINT_AUTHORITY_RPC_ENABLED"])
    if "MEMESCOPE_MINT_AUTHORITY_RPC_URL" in env:
        rpc_raw["url"] = env["MEMESCOPE_MINT_AUTHORITY_RPC_URL"].strip()
    if "MEMESCOPE_MINT_AUTHORITY_RPC_TIMEOUT_SECONDS" in env:
        rpc_raw["timeout_seconds"] = float(env["MEMESCOPE_MINT_AUTHORITY_RPC_TIMEOUT_SECONDS"])
    if "MEMESCOPE_SOLANA_HOLDER_RPC_ENABLED" in env:
        rpc_raw["holder_concentration_enabled"] = _parse_bool(
            env["MEMESCOPE_SOLANA_HOLDER_RPC_ENABLED"]
        )
    if "MEMESCOPE_SOLANA_HOLDER_RPC_MAX_MINTS_PER_SCAN" in env:
        rpc_raw["holder_max_mints_per_scan"] = int(
            env["MEMESCOPE_SOLANA_HOLDER_RPC_MAX_MINTS_PER_SCAN"]
        )
    data["mint_authority_rpc"] = rpc_raw

    live_raw = dict(data.get("live_paper") or {})
    if "MEMESCOPE_LIVE_PAPER_ENABLED" in env:
        live_raw["enabled"] = _parse_bool(env["MEMESCOPE_LIVE_PAPER_ENABLED"])
    data["live_paper"] = live_raw

    quote_raw = dict(data.get("quote") or {})
    if "MEMESCOPE_QUOTE_ENABLED" in env:
        quote_raw["enabled"] = _parse_bool(env["MEMESCOPE_QUOTE_ENABLED"])
    if "MEMESCOPE_QUOTE_BASE_URL" in env:
        quote_raw["base_url"] = env["MEMESCOPE_QUOTE_BASE_URL"].strip()
    if "MEMESCOPE_QUOTE_TIMEOUT_SECONDS" in env:
        quote_raw["timeout_seconds"] = float(env["MEMESCOPE_QUOTE_TIMEOUT_SECONDS"])
    if "MEMESCOPE_QUOTE_MAX_REQUESTS_PER_MINUTE" in env:
        quote_raw["max_requests_per_minute"] = int(env["MEMESCOPE_QUOTE_MAX_REQUESTS_PER_MINUTE"])
    if "MEMESCOPE_QUOTE_MIN_INTERVAL_SECONDS" in env:
        quote_raw["min_interval_seconds"] = float(env["MEMESCOPE_QUOTE_MIN_INTERVAL_SECONDS"])
    if "MEMESCOPE_QUOTE_MAX_AGE_SECONDS" in env:
        quote_raw["max_quote_age_seconds"] = int(env["MEMESCOPE_QUOTE_MAX_AGE_SECONDS"])
    data["quote"] = quote_raw

    birdeye_raw = dict(data.get("birdeye_holder") or {})
    if "api_key" in birdeye_raw:
        raise ValueError("Birdeye API keys must be supplied through environment, not YAML")
    if "MEMESCOPE_BIRDEYE_HOLDER_ENABLED" in env:
        birdeye_raw["enabled"] = _parse_bool(env["MEMESCOPE_BIRDEYE_HOLDER_ENABLED"])
    if "MEMESCOPE_BIRDEYE_HOLDER_MAX_REQUESTS_PER_SCAN" in env:
        birdeye_raw["max_requests_per_scan"] = int(
            env["MEMESCOPE_BIRDEYE_HOLDER_MAX_REQUESTS_PER_SCAN"]
        )
    if "MEMESCOPE_BIRDEYE_HOLDER_MONTHLY_COMPUTE_UNIT_BUDGET" in env:
        birdeye_raw["monthly_compute_unit_budget"] = int(
            env["MEMESCOPE_BIRDEYE_HOLDER_MONTHLY_COMPUTE_UNIT_BUDGET"]
        )
    if "MEMESCOPE_BIRDEYE_HOLDER_API_KEY" in env:
        key_value = env["MEMESCOPE_BIRDEYE_HOLDER_API_KEY"].strip()
        if key_value:
            birdeye_raw["api_key"] = SecretStr(key_value)
    data["birdeye_holder"] = birdeye_raw

    config = Config.model_validate(data)
    if config.llm.enabled is not False:
        raise ValueError("The optional LLM adapter is disabled in this MVP")
    if config.app.environment == "test":
        # Tests may use temporary files and shorter intervals.
        pass
    else:
        config.app.database_path = str(resolve_database_path(config.app.database_path))
    config.config_path = str(config_path)
    return config


def resolve_database_path(value: str) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    return (PROJECT_ROOT / path).resolve() if not (Path.cwd() / path).exists() else (Path.cwd() / path).resolve()
