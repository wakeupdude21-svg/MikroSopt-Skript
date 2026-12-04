"""Tests for SQLite persistence across restarts and manual activity tracking."""

from __future__ import annotations

from datetime import date, timedelta

from app.database import Database
from app.models import (
    ActivityCategory,
    ActivityCreate,
    ActivityStatus,
    ActivityUpdate,
    DailyNoteUpsert,
)
from app.services.activity_service import ActivityService


def test_sqlite_persists_across_restarts(make_settings, temp_db_path):
    settings = make_settings()

    db1 = Database(temp_db_path)
    db1.initialize()
    svc1 = ActivityService(db1, settings)
    created = svc1.create_activity(
        ActivityCreate(
            title="Daily Set Poll",
            category=ActivityCategory.DAILY_SET,
            points_estimate=10,
            notes="Manual check",
        )
    )
    svc1.upsert_daily_note(DailyNoteUpsert(note="Completed morning routine"))
    db1.close()

    # Simulate container restart / volume re-mount
    db2 = Database(temp_db_path)
    db2.initialize()
    svc2 = ActivityService(db2, settings)
    summary = svc2.get_today_summary()
    db2.close()

    assert len(summary.activities) == 1
    assert summary.activities[0].id == created.id
    assert summary.activities[0].title == "Daily Set Poll"
    assert summary.daily_note is not None
    assert summary.daily_note.note == "Completed morning routine"


def test_manual_activity_lifecycle_and_history_streak(make_settings, db):
    settings = make_settings()
    svc = ActivityService(db, settings)
    today_str = svc.current_local_date()
    today_d = date.fromisoformat(today_str)
    yesterday_d = today_d - timedelta(days=1)
    two_days_ago_d = today_d - timedelta(days=2)

    # Seed today — items must start pending (never auto-completed)
    seeded = svc.seed_default_checklist()
    assert seeded.counts.total == 4
    assert seeded.counts.completed == 0
    assert seeded.counts.pending == 4

    # Complete all items for yesterday & 2 days ago to verify streak = 2
    for d in (two_days_ago_d, yesterday_d):
        item = svc.create_activity(
            ActivityCreate(
                title=f"Daily Set {d.isoformat()}",
                category=ActivityCategory.DAILY_SET,
                activity_date=d,
                points_estimate=30,
                status=ActivityStatus.COMPLETED,
            )
        )
        assert item.completed_at is not None

    # Mark first item today completed
    first_id = seeded.activities[0].id
    updated = svc.update_activity(
        first_id, ActivityUpdate(status=ActivityStatus.COMPLETED, notes="Done manually")
    )
    assert updated is not None
    assert updated.status == ActivityStatus.COMPLETED
    assert updated.completed_at is not None

    history = svc.get_history(days=7)
    assert history.total_days_tracked == 3
    assert history.completed_activities == 3
    assert history.total_activities == 6
    assert history.completion_rate_percent == 50.0
    assert history.current_streak_days == 2

    # Delete one item
    assert svc.delete_activity(seeded.activities[1].id) is True
    assert svc.get_activity(seeded.activities[1].id) is None


def test_atomic_notification_slot_across_concurrent_connections(temp_db_path):
    db_a = Database(temp_db_path)
    db_b = Database(temp_db_path)
    db_a.initialize()
    db_b.initialize()
    try:
        assert db_a.claim_notification_slot("2026-12-04", "daily_reminder") is True
        assert db_b.claim_notification_slot("2026-12-04", "daily_reminder") is False
    finally:
        db_a.close()
        db_b.close()
