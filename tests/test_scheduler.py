"""Tests for APScheduler timezone configuration and duplicate reminder prevention."""

from __future__ import annotations

import json

import httpx
import pytest

from app.database import Database
from app.services.activity_service import ActivityService
from app.services.discord_notifier import DiscordNotifier
from app.services.scheduler import ReminderScheduler
from tests.conftest import make_mock_client


@pytest.mark.asyncio
async def test_scheduler_prevents_duplicate_daily_and_upcoming_reminders(
    make_settings, temp_db_path
):
    settings = make_settings(notify_delivery_confirmation=True)
    sent_titles: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        sent_titles.append(payload["embeds"][0]["title"])
        return httpx.Response(204)

    client = make_mock_client(handler)

    # First run
    db1 = Database(temp_db_path)
    db1.initialize()
    svc1 = ActivityService(db1, settings)
    notifier1 = DiscordNotifier(settings, client=client)
    sched1 = ReminderScheduler(settings, db1, svc1, notifier1)

    res1 = await sched1.run_daily_reminder()
    up1 = await sched1.run_upcoming_alert()
    assert res1["status"] == "sent"
    assert res1["delivery_confirmed"] is True
    assert up1["status"] == "sent"
    # 1 daily reminder + 1 delivery confirmation + 1 upcoming alert = 3 embeds
    assert len(sent_titles) == 3
    db1.close()

    # Simulate restart on the same day: second run MUST be skipped as duplicate
    db2 = Database(temp_db_path)
    db2.initialize()
    svc2 = ActivityService(db2, settings)
    notifier2 = DiscordNotifier(settings, client=client)
    sched2 = ReminderScheduler(settings, db2, svc2, notifier2)

    res2 = await sched2.run_daily_reminder()
    up2 = await sched2.run_upcoming_alert()
    assert res2["status"] == "skipped_duplicate"
    assert up2["status"] == "skipped_duplicate"
    assert len(sent_titles) == 3  # No additional Discord webhooks fired

    db2.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_scheduler_registers_jobs_with_asia_kathmandu_timezone(make_settings, db):
    settings = make_settings(
        scheduler_enabled=True,
        reminder_time="09:15",
        reminder_timezone="Asia/Kathmandu",
        upcoming_lead_minutes=30,
    )
    client = make_mock_client(lambda req: httpx.Response(204))
    notifier = DiscordNotifier(settings, client=client)
    svc = ActivityService(db, settings)
    scheduler = ReminderScheduler(settings, db, svc, notifier)

    scheduler.start()
    try:
        assert scheduler.is_running is True
        daily_job = scheduler._scheduler.get_job("daily_reminder")
        upcoming_job = scheduler._scheduler.get_job("upcoming_activity")
        assert daily_job is not None
        assert upcoming_job is not None
        assert daily_job.next_run_time is not None
        assert str(daily_job.next_run_time.tzinfo) == "Asia/Kathmandu"
        assert daily_job.next_run_time.hour == 9
        assert daily_job.next_run_time.minute == 15
        assert upcoming_job.next_run_time.hour == 8
        assert upcoming_job.next_run_time.minute == 45
    finally:
        scheduler.shutdown()
        await client.aclose()


@pytest.mark.asyncio
async def test_failed_delivery_allows_subsequent_retry(make_settings, db):
    settings = make_settings(discord_max_retries=1, notify_delivery_confirmation=False)
    should_fail = True

    def handler(request: httpx.Request) -> httpx.Response:
        if should_fail:
            return httpx.Response(500, text="Temporary outage")
        return httpx.Response(204)

    client = make_mock_client(handler)
    notifier = DiscordNotifier(settings, client=client)
    svc = ActivityService(db, settings)
    scheduler = ReminderScheduler(settings, db, svc, notifier)

    first = await scheduler.run_daily_reminder()
    assert first["status"] == "failed"

    should_fail = False
    second = await scheduler.run_daily_reminder()
    assert second["status"] == "sent"

    third = await scheduler.run_daily_reminder()
    assert third["status"] == "skipped_duplicate"
    await client.aclose()
