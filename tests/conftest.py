"""Pytest fixtures for Microsoft Rewards Companion tests."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.database import Database


@pytest.fixture()
def temp_db_path(tmp_path: Path) -> str:
    return str(tmp_path / "data" / "rewards.db")


@pytest.fixture()
def make_settings(temp_db_path: str) -> Callable[..., Settings]:
    def _factory(**overrides) -> Settings:
        defaults = {
            "discord_webhook_url": SecretStr(
                "https://discord.com/api/webhooks/111222333/secret-webhook-token-xyz"
            ),
            "api_auth_token": SecretStr("super-secret-api-token-for-tests-123"),
            "reminder_time": "09:00",
            "reminder_timezone": "Asia/Kathmandu",
            "upcoming_lead_minutes": 30,
            "scheduler_enabled": False,
            "database_path": temp_db_path,
            "log_level": "INFO",
            "log_format": "json",
            "environment": "test",
            "discord_max_retries": 3,
            "discord_retry_base_seconds": 0.1,
            "discord_timeout_seconds": 2.0,
            "notify_on_startup": False,
            "notify_on_shutdown": False,
            "notify_delivery_confirmation": True,
        }
        defaults.update(overrides)
        return Settings(**defaults)

    return _factory


@pytest.fixture()
def db(temp_db_path: str) -> Database:
    database = Database(temp_db_path)
    database.initialize()
    yield database
    database.close()


def make_mock_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    transport = httpx.MockTransport(handler)
    return httpx.AsyncClient(transport=transport)
