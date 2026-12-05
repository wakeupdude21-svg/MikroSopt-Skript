"""Application configuration and startup validation."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_PLACEHOLDER_WEBHOOK_MARKERS = ("YOUR_WEBHOOK_ID", "YOUR_WEBHOOK_TOKEN", "replace-with")
_PLACEHOLDER_TOKEN_MARKERS = ("replace-with-strong-random-bearer-token", "changeme")


class Settings(BaseSettings):
    """Validated runtime settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Required credentials / secrets
    discord_webhook_url: SecretStr = Field(..., description="Discord Incoming Webhook URL")
    api_auth_token: SecretStr = Field(..., description="Bearer token for management HTTP API")

    # Scheduling
    reminder_time: str = Field(default="09:00", description="Daily reminder time (HH:MM 24h)")
    reminder_timezone: str = Field(default="Asia/Kathmandu", description="IANA timezone name")
    upcoming_lead_minutes: int = Field(
        default=30,
        ge=0,
        le=720,
        description="Minutes before daily reminder to send upcoming alert (0 disables)",
    )
    scheduler_enabled: bool = Field(
        default=True, description="Enable APScheduler inside worker process"
    )

    # Persistence
    database_path: str = Field(
        default="/data/rewards.db", description="SQLite database file path"
    )

    # Runtime & Logging
    run_mode: Literal["worker", "cron"] = Field(default="worker")
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: str = Field(default="INFO")
    log_format: Literal["json", "text"] = Field(default="json")
    environment: str = Field(default="production")

    # Discord notification reliability
    discord_max_retries: int = Field(default=3, ge=1, le=10)
    discord_retry_base_seconds: float = Field(default=1.5, ge=0.1, le=30.0)
    discord_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)
    notify_on_startup: bool = Field(default=True)
    notify_on_shutdown: bool = Field(default=True)
    notify_delivery_confirmation: bool = Field(default=True)

    # Optional Discord Interactions (Slash Commands)
    discord_public_key: str | None = Field(default=None)
    discord_application_id: str | None = Field(default=None)
    discord_bot_token: SecretStr | None = Field(default=None)

    # Optional user-directed Playwright inspector
    inspector_enabled: bool = Field(default=False)
    inspector_allowed_hosts: str = Field(default="rewards.bing.com,www.bing.com")
    inspector_timeout_seconds: int = Field(default=20, ge=5, le=60)

    # Integrated Microsoft-Rewards-Script (Node.js headless runner)
    script_enabled: bool = Field(default=True)
    script_headless: bool = Field(default=True)
    script_schedule_enabled: bool = Field(default=False)
    script_run_time: str = Field(default="09:05")
    script_run_on_startup: bool = Field(default=False)
    script_timeout_seconds: int = Field(default=3600, ge=30, le=14400)
    script_sync_discord_webhook: bool = Field(default=True)
    script_data_dir: str | None = Field(default=None)

    @field_validator("discord_webhook_url")
    @classmethod
    def _validate_webhook_url(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw:
            raise ValueError("DISCORD_WEBHOOK_URL must not be empty")
        for marker in _PLACEHOLDER_WEBHOOK_MARKERS:
            if marker in raw:
                raise ValueError("DISCORD_WEBHOOK_URL contains an unreplaced placeholder value")
        parsed = urlparse(raw)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("DISCORD_WEBHOOK_URL must be a valid HTTPS URL")
        if "/api/webhooks/" not in parsed.path:
            raise ValueError("DISCORD_WEBHOOK_URL must point to a Discord /api/webhooks/ endpoint")
        return SecretStr(raw)

    @field_validator("api_auth_token")
    @classmethod
    def _validate_api_token(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if len(raw) < 12:
            raise ValueError("API_AUTH_TOKEN must be at least 12 characters long")
        lowered = raw.lower()
        for marker in _PLACEHOLDER_TOKEN_MARKERS:
            if marker in lowered:
                raise ValueError("API_AUTH_TOKEN contains an unreplaced placeholder value")
        return SecretStr(raw)

    @field_validator("reminder_time", "script_run_time")
    @classmethod
    def _validate_reminder_time(cls, value: str) -> str:
        cleaned = value.strip()
        if not _TIME_PATTERN.match(cleaned):
            raise ValueError("Time setting must be in 24-hour HH:MM format (e.g., 09:00)")
        return cleaned

    @field_validator("reminder_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        try:
            ZoneInfo(cleaned)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid IANA timezone: {cleaned}") from exc
        return cleaned

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        upper = value.strip().upper()
        valid = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if upper not in valid:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(valid)}")
        return upper

    @field_validator("discord_public_key")
    @classmethod
    def _validate_public_key(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        cleaned = value.strip()
        if len(cleaned) != 64:
            raise ValueError("DISCORD_PUBLIC_KEY must be a 64-character hex string")
        try:
            bytes.fromhex(cleaned)
        except ValueError as exc:
            raise ValueError("DISCORD_PUBLIC_KEY must be valid hexadecimal") from exc
        return cleaned

    @property
    def reminder_hour(self) -> int:
        return int(self.reminder_time.split(":")[0])

    @property
    def reminder_minute(self) -> int:
        return int(self.reminder_time.split(":")[1])

    @property
    def script_run_hour(self) -> int:
        return int(self.script_run_time.split(":")[0])

    @property
    def script_run_minute(self) -> int:
        return int(self.script_run_time.split(":")[1])

    @property
    def upcoming_hour_minute(self) -> tuple[int, int] | None:
        if self.upcoming_lead_minutes <= 0:
            return None
        total_minutes = (self.reminder_hour * 60 + self.reminder_minute - self.upcoming_lead_minutes) % (
            24 * 60
        )
        return total_minutes // 60, total_minutes % 60

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.reminder_timezone)

    @property
    def allowed_inspector_hosts(self) -> list[str]:
        return [
            host.strip().lower()
            for host in self.inspector_allowed_hosts.split(",")
            if host.strip()
        ]

    def secret_strings(self) -> list[str]:
        """Return configured secret strings for log redaction."""
        secrets: list[str] = []
        webhook = self.discord_webhook_url.get_secret_value()
        if webhook:
            secrets.append(webhook)
            # Also redact the webhook token path segment even if query params exist
            path_parts = urlparse(webhook).path.rstrip("/").split("/")
            if len(path_parts) >= 2 and path_parts[-1]:
                secrets.append(path_parts[-1])
        token = self.api_auth_token.get_secret_value()
        if token:
            secrets.append(token)
        if self.discord_bot_token:
            bot_tok = self.discord_bot_token.get_secret_value().strip()
            if bot_tok:
                secrets.append(bot_tok)
        return secrets


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached validated Settings instance."""
    return Settings()  # type: ignore[call-arg]
