"""Application configuration loaded from environment variables / .env."""

from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    app_name: str = "Dellivery NDR Rescue"
    database_url: str = "sqlite:///./dellivery.db"
    log_level: str = "INFO"

    # --- TMS ---
    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: SecretStr = SecretStr("")
    tms_timeout_seconds: float = 10.0
    tms_max_retries: int = 4
    tms_backoff_base_seconds: float = 0.5
    tms_backoff_max_seconds: float = 8.0
    tms_rate_limit_per_minute: int = 30
    tms_poll_interval_seconds: int = 60

    # --- outreach / reminders (all times IST) ---
    contact_sla_minutes: int = 30
    reminder_delay_minutes: int = 60
    reminder_grace_hours: int = 2
    quiet_start_hour_ist: int = 21
    quiet_end_hour_ist: int = 9

    # --- eval hooks ---
    enable_eval_hooks: bool = False

    # --- background worker (poller + reminder tick + job resume) ---
    # Off by default so local tests / demo servers never touch the TMS unless asked.
    background_worker_enabled: bool = False
    worker_interval_seconds: int = 20
    tms_poll_enabled: bool = False
    auto_start_conversations: bool = False
    poll_max_new_per_tick: int = 25
    poll_max_pages_per_tick: int = 5

    # --- LLM (Gemini free tier behind one swappable extractor interface) ---
    # llm_provider: "auto" (Gemini when a key is set, otherwise the local rule extractor),
    #               "gemini", or "rules".
    llm_provider: str = "auto"
    llm_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: SecretStr = SecretStr("")
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    llm_timeout_seconds: float = 20.0
    llm_max_output_tokens: int = 700
    llm_max_retries: int = 1
    llm_retry_backoff_seconds: float = 1.0

    # --- ops console / signed sessions (Part 3) ---
    session_secret: SecretStr = SecretStr("change-me-in-production")
    ops_username: str = "ops"
    ops_password: SecretStr = SecretStr("change-me")
    ops_session_ttl_hours: int = 12

    # --- pilot metrics: notional LLM list price (Gemini free tier actual = Rs 0) ---
    llm_price_input_usd_per_million: float = 0.10
    llm_price_output_usd_per_million: float = 0.40
    usd_inr_rate: float = 88.0

    # --- brand config (used from Part 4 onwards) ---
    brand_config_dir: str = "config/brands"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
