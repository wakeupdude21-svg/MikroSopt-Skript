"""Tests for inspector host validation and CLI entrypoints."""

from __future__ import annotations

import pytest

from app.cli import main as cli_main
from app.services.inspector import DisallowedUrlError, validate_inspection_url


def test_inspector_url_validation():
    allowed = ["rewards.bing.com", "www.bing.com"]
    assert validate_inspection_url("https://rewards.bing.com/", allowed) == "https://rewards.bing.com/"

    with pytest.raises(DisallowedUrlError):
        validate_inspection_url("http://rewards.bing.com/", allowed)

    with pytest.raises(DisallowedUrlError):
        validate_inspection_url("https://evil.example.com/", allowed)

    with pytest.raises(DisallowedUrlError):
        validate_inspection_url("https://user:pass@rewards.bing.com/", allowed)


def test_cli_init_db(monkeypatch, temp_db_path):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/111/test-token-1234")
    monkeypatch.setenv("API_AUTH_TOKEN", "cli-test-bearer-token-12345")
    monkeypatch.setenv("DATABASE_PATH", temp_db_path)

    from app.config import get_settings

    get_settings.cache_clear()
    exit_code = cli_main(["init-db"])
    get_settings.cache_clear()
    assert exit_code == 0
