"""Tests for Discord webhook embed formatting, retries, and 429 rate-limit handling."""

from __future__ import annotations

import json

import httpx
import pytest

from app.models import (
    ActivityCategory,
    ActivityCounts,
    ActivityRecord,
    ActivityStatus,
    TodaySummary,
)
from app.services.discord_notifier import DiscordNotifier
from tests.conftest import make_mock_client


def _sample_summary() -> TodaySummary:
    act = ActivityRecord(
        id=1,
        activity_date="2026-12-04",
        title="Daily Poll",
        category=ActivityCategory.DAILY_SET,
        status=ActivityStatus.PENDING,
        points_estimate=10,
        notes=None,
        created_at="2026-12-04T03:00:00+00:00",
        updated_at="2026-12-04T03:00:00+00:00",
        completed_at=None,
    )
    return TodaySummary(
        date="2026-12-04",
        timezone="Asia/Kathmandu",
        activities=[act],
        daily_note=None,
        counts=ActivityCounts(
            total=1,
            completed=0,
            pending=1,
            skipped=0,
            estimated_points_total=10,
            estimated_points_completed=0,
        ),
    )


@pytest.mark.asyncio
async def test_discord_retries_on_500_then_succeeds(make_settings):
    settings = make_settings(discord_max_retries=3)
    calls = 0
    captured_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        if calls < 3:
            return httpx.Response(502, text="Bad Gateway")
        return httpx.Response(204)

    client = make_mock_client(handler)
    notifier = DiscordNotifier(settings, client=client)
    ok, attempts, err = await notifier.send_daily_reminder(_sample_summary())
    await client.aclose()

    assert ok is True
    assert attempts == 3
    assert err is None
    embed = captured_payloads[-1]["embeds"][0]
    assert "Daily Microsoft Rewards Routine Reminder" in embed["title"]
    assert "timestamp" in embed


@pytest.mark.asyncio
async def test_discord_handles_429_retry_after(make_settings):
    settings = make_settings(discord_max_retries=2)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "0.01"},
                json={"retry_after": 0.01},
            )
        return httpx.Response(204)

    client = make_mock_client(handler)
    notifier = DiscordNotifier(settings, client=client)
    ok, attempts, err = await notifier.send_delivery_confirmation("2026-12-04", 1)
    await client.aclose()

    assert ok is True
    assert attempts == 2
    assert err is None


@pytest.mark.asyncio
async def test_discord_does_not_retry_400_and_redacts_secrets_in_errors(make_settings):
    settings = make_settings(discord_max_retries=3)
    calls = 0
    captured_embeds = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        captured_embeds.append(json.loads(request.content.decode("utf-8")))
        if calls == 1:
            return httpx.Response(400, text="Bad payload")
        return httpx.Response(204)

    client = make_mock_client(handler)
    notifier = DiscordNotifier(settings, client=client)
    ok, attempts, err = await notifier.send_activity_checklist(_sample_summary())
    assert ok is False
    assert attempts == 1  # No retries on 400
    assert err is not None

    # Error notification should scrub secrets before sending
    webhook = settings.discord_webhook_url.get_secret_value()
    err_ok, _, _ = await notifier.send_error_notification(
        context="test_job",
        error_message=f"Transport failed calling {webhook}",
    )
    await client.aclose()

    assert err_ok is True
    error_embed_text = json.dumps(captured_embeds[-1])
    assert webhook not in error_embed_text
    assert "secret-webhook-token-xyz" not in error_embed_text


@pytest.mark.asyncio
async def test_discord_startup_shutdown_and_upcoming_embeds(make_settings):
    settings = make_settings()
    sent_titles = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        sent_titles.append(payload["embeds"][0]["title"])
        return httpx.Response(204)

    client = make_mock_client(handler)
    notifier = DiscordNotifier(settings, client=client)
    await notifier.send_startup_notification(scheduler_running=True)
    await notifier.send_upcoming_activity(_sample_summary(), "09:00", 30)
    await notifier.send_shutdown_notification(reason="Deploy restart")
    await client.aclose()

    assert len(sent_titles) == 3
    assert "Started" in sent_titles[0]
    assert "Upcoming" in sent_titles[1]
    assert "Stopping" in sent_titles[2]
