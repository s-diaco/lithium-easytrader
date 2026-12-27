"""Application settings, order YAML schema, and EasyTrader selector configuration."""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .timeutil import now_tehran, parse_execute_at

logger = logging.getLogger(__name__)

OrderSide = Literal["buy", "sell"]
OpenClickMode = Literal["direct_http", "in_page_fetch", "in_page", "single"]
ClickLeadEstimator = Literal["min", "median"]
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
DEFAULT_INSECURE_SECRET = "change-me-generate-a-long-random-secret"


def generate_order_id() -> str:
    """Generate a unique, URL- and filename-safe order_id matching ORDER_ID_RE."""
    ts = now_tehran().strftime("%Y%m%d-%H%M%S")
    return f"ord-{ts}-{secrets.token_hex(4)}"


class OrderInput(BaseModel):
    """Validated order definition loaded from YAML or Web UI."""

    order_id: str = Field(default_factory=generate_order_id, min_length=1, max_length=64)
    symbol: str = Field(..., min_length=1, max_length=32)
    side: OrderSide
    quantity: int = Field(..., gt=0, le=100_000_000)
    price: int = Field(..., gt=0, le=1_000_000_000)
    execute_at: datetime
    max_total_value: int | None = Field(default=None, gt=0)
    enabled: bool = True
    dry_run: bool = True
    retry_max_attempts: int | None = Field(default=None, ge=1, le=30)
    retry_window_ms: int | None = Field(default=None, ge=0, le=30_000)
    retry_interval_ms: int | None = Field(default=None, ge=300, le=5_000)
    notes: str = Field(default="", max_length=500)

    @field_validator("order_id", mode="before")
    @classmethod
    def validate_order_id(cls, value: object) -> str:
        if value is None:
            return generate_order_id()
        if not isinstance(value, str):
            raise ValueError("order_id must be a string")
        cleaned = value.strip()
        if not cleaned:
            return generate_order_id()
        if not ORDER_ID_RE.match(cleaned):
            raise ValueError(
                "order_id must match ^[A-Za-z0-9_.-]{1,64}$ (letters, digits, _, ., -)"
            )
        return cleaned

    @field_validator("symbol")
    @classmethod
    def validate_symbol(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("symbol cannot be empty")
        return cleaned

    @field_validator("execute_at", mode="before")
    @classmethod
    def validate_execute_at(cls, value: str | datetime) -> datetime:
        return parse_execute_at(value)

    @property
    def total_value(self) -> int:
        """Compute total order value in integer Rials."""
        return self.quantity * self.price

    @model_validator(mode="after")
    def validate_value_cap(self) -> OrderInput:
        if self.max_total_value is not None and self.total_value > self.max_total_value:
            raise ValueError(
                f"Order total value ({self.total_value:,} IRR) exceeds "
                f"max_total_value ({self.max_total_value:,} IRR)"
            )
        return self

    def resolve_max_total_value(self, default_cap: int) -> int:
        """Apply default safety cap when max_total_value is omitted, and enforce it."""
        effective_cap = self.max_total_value if self.max_total_value is not None else default_cap
        if self.total_value > effective_cap:
            raise ValueError(
                f"Order total value ({self.total_value:,} IRR) exceeds "
                f"safety cap ({effective_cap:,} IRR)"
            )
        return effective_cap

    def resolve_retry_policy(
        self,
        *,
        default_max_attempts: int,
        default_window_ms: int,
        default_interval_ms: int,
        min_symbol_interval_ms: int,
        max_allowed_attempts: int,
        max_allowed_window_ms: int,
    ) -> tuple[int, int, int]:
        """Resolve and validate per-order retry policy against safety & SEO 300ms bounds."""
        attempts = (
            self.retry_max_attempts
            if self.retry_max_attempts is not None
            else default_max_attempts
        )
        window_ms = (
            self.retry_window_ms
            if self.retry_window_ms is not None
            else default_window_ms
        )
        interval_ms = (
            self.retry_interval_ms
            if self.retry_interval_ms is not None
            else max(default_interval_ms, min_symbol_interval_ms)
        )
        if attempts > max_allowed_attempts:
            raise ValueError(
                f"retry_max_attempts ({attempts}) exceeds cap ({max_allowed_attempts})"
            )
        if window_ms > max_allowed_window_ms:
            raise ValueError(
                f"retry_window_ms ({window_ms}ms) exceeds cap ({max_allowed_window_ms}ms)"
            )
        if interval_ms < min_symbol_interval_ms:
            raise ValueError(
                f"retry_interval_ms ({interval_ms}ms) must be >= "
                f"min_symbol_order_interval_ms ({min_symbol_interval_ms}ms)"
            )
        return attempts, window_ms, interval_ms


class OrdersFile(BaseModel):
    """Top-level schema for orders.yaml files."""

    orders: list[OrderInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def ensure_unique_order_ids(self) -> OrdersFile:
        seen: set[str] = set()
        for item in self.orders:
            if item.order_id in seen:
                raise ValueError(f"Duplicate order_id in YAML file: {item.order_id!r}")
            seen.add(item.order_id)
        return self


class SelectorsConfig(BaseModel):
    """Decoupled EasyTrader UI selectors and timeout settings."""

    base_url: str = "https://d.easytrader.ir/"
    trade_url: str = "https://d.easytrader.ir/"
    navigation_timeout_ms: int = Field(default=20_000, ge=1000, le=120_000)
    action_timeout_ms: int = Field(default=8_000, ge=500, le=60_000)
    confirm_wait_ms: int = Field(default=5_000, ge=500, le=60_000)
    confirm_poll_ms: int = Field(default=50, ge=20, le=500)
    authenticated_indicators: list[str] = Field(default_factory=list)
    login_indicators: list[str] = Field(default_factory=list)
    symbol_search_trigger: list[str] = Field(default_factory=list)
    symbol_search_input: list[str] = Field(default_factory=list)
    symbol_result_item_template: list[str] = Field(default_factory=list)
    buy_tab: list[str] = Field(default_factory=list)
    sell_tab: list[str] = Field(default_factory=list)
    quantity_input: list[str] = Field(default_factory=list)
    price_input: list[str] = Field(default_factory=list)
    submit_button: list[str] = Field(default_factory=list)
    confirm_button: list[str] = Field(default_factory=list)
    success_indicators: list[str] = Field(default_factory=list)
    error_indicators: list[str] = Field(default_factory=list)
    retry_error_keywords: list[str] = Field(default_factory=list)


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    tz: str = "Asia/Tehran"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    data_dir: Path = Path("data")
    artifacts_dir: Path = Path("artifacts")
    selectors_file: Path = Path("selectors.yaml")
    broker_base_url: str = "https://d.easytrader.ir/"
    broker_server_time_url: str = ""

    dashboard_username: str = "admin"
    dashboard_password_hash: str = ""
    dashboard_password: str = ""
    session_secret_key: str = ""
    session_cookie_secure: bool = True

    force_dry_run: bool = True
    precheck_seconds: int = Field(default=600, ge=30, le=7200)
    prewarm_seconds: int = Field(default=60, ge=5, le=600)
    late_grace_seconds: float = Field(default=2.0, ge=0.0, le=30.0)
    default_max_order_value: int = Field(default=500_000_000, gt=0)
    max_clock_drift_ms: int = Field(default=500, ge=10, le=60_000)

    min_symbol_order_interval_ms: int = Field(default=350, ge=300, le=5_000)
    default_retry_max_attempts: int = Field(default=1, ge=1, le=30)
    default_retry_window_ms: int = Field(default=0, ge=0, le=30_000)
    default_retry_interval_ms: int = Field(default=350, ge=300, le=5_000)
    max_allowed_retry_attempts: int = Field(default=20, ge=1, le=30)
    max_allowed_retry_window_ms: int = Field(default=15_000, ge=0, le=30_000)

    broker_clock_sync_enabled: bool = True
    compensate_broker_clock_offset: bool = False
    max_broker_clock_compensation_ms: int = Field(default=3_000, ge=0, le=10_000)
    open_click_mode: OpenClickMode = "in_page"
    open_click_lead_enabled: bool = False
    open_click_lead_probes: int = Field(default=3, ge=2, le=6)
    open_click_lead_safety_margin_ms: int = Field(default=15, ge=0, le=200)
    open_click_lead_max_ms: int = Field(default=500, ge=50, le=2000)
    open_click_lead_guard_s: int = Field(default=15, ge=5, le=45)
    open_click_lead_estimator: ClickLeadEstimator = "min"
    open_click_lead_include_one_way: bool = False
    open_target_bias_ms: int = Field(default=0, ge=-200, le=200)

    playwright_headless: bool = True
    playwright_chromium_executable_path: str = ""
    browser_idle_close_seconds: int = Field(default=20, ge=5, le=600)
    playwright_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    playwright_proxy_server: str = ""
    playwright_proxy_username: str = ""
    playwright_proxy_password: str = ""
    interactive_login_timeout_seconds: int = Field(default=300, ge=30, le=900)
    interactive_login_idle_seconds: int = Field(default=120, ge=15, le=600)
    interactive_login_jpeg_quality: int = Field(default=70, ge=30, le=95)

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    _ephemeral_secret: str | None = None

    @field_validator("open_click_mode", mode="before")
    @classmethod
    def normalize_open_click_mode(cls, value: object) -> object:
        if value is None:
            return "in_page"
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if not cleaned:
                return "in_page"
            if cleaned == "pair":
                logger.warning("OPEN_CLICK_MODE='pair' has been removed; coercing to 'in_page'.")
                return "in_page"
            return cleaned
        return value

    @field_validator("open_click_lead_estimator", mode="before")
    @classmethod
    def normalize_open_click_lead_estimator(cls, value: object) -> object:
        if value is None:
            return "min"
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if not cleaned:
                return "min"
            return cleaned
        return value

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ledger.db"

    @property
    def storage_state_path(self) -> Path:
        return self.data_dir / "storage_state.json"

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    def user_storage_state_path(self, user_id: int) -> Path:
        """Return per-user EasyTrader storage_state.json path inside sessions_dir."""
        return self.sessions_dir / f"user_{user_id}.json"

    def ensure_directories(self) -> None:
        """Create required runtime directories safely."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    def effective_session_secret(self) -> str:
        """Return configured signing secret, falling back to ephemeral per-process secret."""
        configured = self.session_secret_key.strip()
        if configured and configured != DEFAULT_INSECURE_SECRET:
            return configured
        if self._ephemeral_secret is None:
            logger.warning(
                "SESSION_SECRET_KEY is unset or placeholder; using ephemeral in-memory secret "
                "(sessions will reset on restart). Set a strong SESSION_SECRET_KEY in .env."
            )
            self._ephemeral_secret = secrets.token_urlsafe(48)
        return self._ephemeral_secret

    def has_dashboard_credentials(self) -> bool:
        """Return True if a password hash or fallback password is configured."""
        return bool(self.dashboard_password_hash.strip() or self.dashboard_password)

    def playwright_proxy_settings(self) -> dict[str, str] | None:
        """Build Playwright proxy dictionary when PLAYWRIGHT_PROXY_SERVER is configured."""
        server = self.playwright_proxy_server.strip()
        if not server:
            return None
        proxy: dict[str, str] = {"server": server}
        username = self.playwright_proxy_username.strip()
        if username:
            proxy["username"] = username
            if self.playwright_proxy_password:
                proxy["password"] = self.playwright_proxy_password
        return proxy


def load_orders_yaml(path: Path) -> OrdersFile:
    """Read and validate an orders YAML file."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return OrdersFile(orders=[])
    if not isinstance(raw, dict):
        raise ValueError("orders YAML root must be a mapping containing 'orders:'")
    return OrdersFile.model_validate(raw)


def load_selectors(path: Path) -> SelectorsConfig:
    """Load EasyTrader selectors YAML or return defaults if path missing."""
    if not path.exists():
        logger.warning("Selectors file %s not found; using empty defaults.", path)
        return SelectorsConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return SelectorsConfig.model_validate(raw)
