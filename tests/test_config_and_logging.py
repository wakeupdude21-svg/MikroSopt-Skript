"""Tests for startup settings validation, timezone handling, and secret redaction."""

from __future__ import annotations

import json
import logging

import pytest
from pydantic import SecretStr, ValidationError

from app.config import Settings
from app.logging_config import JsonFormatter, SecretRedactingFilter, redact_secrets


def test_default_timezone_is_asia_kathmandu(make_settings):
    settings = make_settings()
    assert settings.reminder_timezone == "Asia/Kathmandu"
    assert settings.tz.key == "Asia/Kathmandu"
    assert settings.reminder_hour == 9
    assert settings.reminder_minute == 0
    assert settings.upcoming_hour_minute == (8, 30)


def test_upcoming_wraps_past_midnight(make_settings):
    settings = make_settings(reminder_time="00:15", upcoming_lead_minutes=30)
    assert settings.upcoming_hour_minute == (23, 45)


def test_invalid_startup_settings_rejected(temp_db_path):
    with pytest.raises(ValidationError):
        Settings(
            discord_webhook_url=SecretStr("https://discord.com/api/webhooks/YOUR_WEBHOOK_ID/abc"),
            api_auth_token=SecretStr("valid-long-test-token-123"),
            database_path=temp_db_path,
        )

    with pytest.raises(ValidationError):
        Settings(
            discord_webhook_url=SecretStr("https://discord.com/api/webhooks/123/real-token"),
            api_auth_token=SecretStr("short"),
            database_path=temp_db_path,
        )

    with pytest.raises(ValidationError):
        Settings(
            discord_webhook_url=SecretStr("https://discord.com/api/webhooks/123/real-token"),
            api_auth_token=SecretStr("valid-long-test-token-123"),
            reminder_time="25:99",
            database_path=temp_db_path,
        )

    with pytest.raises(ValidationError):
        Settings(
            discord_webhook_url=SecretStr("https://discord.com/api/webhooks/123/real-token"),
            api_auth_token=SecretStr("valid-long-test-token-123"),
            reminder_timezone="Mars/Olympus_Mons",
            database_path=temp_db_path,
        )


def test_secret_redaction_in_logs(make_settings):
    settings = make_settings()
    secrets = settings.secret_strings()
    webhook = settings.discord_webhook_url.get_secret_value()
    api_token = settings.api_auth_token.get_secret_value()

    raw = f"POST {webhook} failed with Authorization: Bearer {api_token}"
    scrubbed = redact_secrets(raw, secrets)
    assert webhook not in scrubbed
    assert "secret-webhook-token-xyz" not in scrubbed
    assert api_token not in scrubbed

    filt = SecretRedactingFilter(secrets)
    formatter = JsonFormatter(secrets)
    record = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Failed calling %s with token %s",
        args=(webhook, api_token),
        exc_info=None,
    )
    record.extra_url = webhook
    assert filt.filter(record) is True
    formatted = formatter.format(record)
    parsed = json.loads(formatted)
    assert webhook not in formatted
    assert api_token not in formatted
    assert parsed["extra_url"] == "[REDACTED_DISCORD_WEBHOOK]"


def test_webhook_with_query_params_redacts_token(make_settings):
    settings = make_settings(
        discord_webhook_url=SecretStr(
            "https://discord.com/api/webhooks/111222333/query-secret-token?thread_id=98765"
        )
    )
    secrets = settings.secret_strings()
    assert "query-secret-token" in secrets
    scrubbed = redact_secrets("token=query-secret-token leaked", secrets)
    assert "query-secret-token" not in scrubbed
