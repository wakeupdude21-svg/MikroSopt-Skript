"""Manual activity tracking, daily notes, and historical progress service."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from app.config import Settings
from app.database import Database
from app.models import (
    ActivityCategory,
    ActivityCounts,
    ActivityCreate,
    ActivityRecord,
    ActivityStatus,
    ActivityUpdate,
    DailyNoteRecord,
    DailyNoteUpsert,
    HistoryDaySummary,
    HistoryResponse,
    TodaySummary,
)


def _row_to_activity(row: sqlite3.Row) -> ActivityRecord:
    return ActivityRecord(
        id=int(row["id"]),
        activity_date=str(row["activity_date"]),
        title=str(row["title"]),
        category=ActivityCategory(row["category"]),
        status=ActivityStatus(row["status"]),
        points_estimate=int(row["points_estimate"]),
        notes=row["notes"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        completed_at=row["completed_at"],
    )


def _row_to_note(row: sqlite3.Row) -> DailyNoteRecord:
    return DailyNoteRecord(
        log_date=str(row["log_date"]),
        note=str(row["note"]),
        updated_at=str(row["updated_at"]),
    )


def compute_counts(activities: list[ActivityRecord]) -> ActivityCounts:
    completed = sum(1 for a in activities if a.status == ActivityStatus.COMPLETED)
    pending = sum(1 for a in activities if a.status == ActivityStatus.PENDING)
    skipped = sum(1 for a in activities if a.status == ActivityStatus.SKIPPED)
    points_total = sum(a.points_estimate for a in activities)
    points_completed = sum(
        a.points_estimate for a in activities if a.status == ActivityStatus.COMPLETED
    )
    return ActivityCounts(
        total=len(activities),
        completed=completed,
        pending=pending,
        skipped=skipped,
        estimated_points_total=points_total,
        estimated_points_completed=points_completed,
    )


class ActivityService:
    """Manages manual Rewards checklists, notes, and historical summaries."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def current_local_date(self) -> str:
        """Return today's YYYY-MM-DD string in the configured timezone."""
        return datetime.now(self.settings.tz).date().isoformat()

    def create_activity(self, payload: ActivityCreate) -> ActivityRecord:
        target_date = (
            payload.activity_date.isoformat()
            if payload.activity_date is not None
            else self.current_local_date()
        )
        row = self.db.create_activity(
            activity_date=target_date,
            title=payload.title.strip(),
            category=payload.category.value,
            status=payload.status.value,
            points_estimate=payload.points_estimate,
            notes=payload.notes.strip() if payload.notes else None,
        )
        return _row_to_activity(row)

    def get_activity(self, activity_id: int) -> ActivityRecord | None:
        row = self.db.get_activity(activity_id)
        return _row_to_activity(row) if row is not None else None

    def update_activity(
        self, activity_id: int, payload: ActivityUpdate
    ) -> ActivityRecord | None:
        row = self.db.update_activity(
            activity_id,
            title=payload.title.strip() if payload.title is not None else None,
            category=payload.category.value if payload.category is not None else None,
            status=payload.status.value if payload.status is not None else None,
            points_estimate=payload.points_estimate,
            notes=payload.notes.strip() if payload.notes is not None else None,
        )
        return _row_to_activity(row) if row is not None else None

    def delete_activity(self, activity_id: int) -> bool:
        return self.db.delete_activity(activity_id)

    def upsert_daily_note(self, payload: DailyNoteUpsert) -> DailyNoteRecord:
        target_date = (
            payload.log_date.isoformat()
            if payload.log_date is not None
            else self.current_local_date()
        )
        row = self.db.upsert_daily_note(target_date, payload.note.strip())
        return _row_to_note(row)

    def get_today_summary(self, target_date: str | None = None) -> TodaySummary:
        resolved_date = target_date or self.current_local_date()
        rows = self.db.list_activities_by_date(resolved_date)
        activities = [_row_to_activity(r) for r in rows]
        note_row = self.db.get_daily_note(resolved_date)
        daily_note = _row_to_note(note_row) if note_row is not None else None
        return TodaySummary(
            date=resolved_date,
            timezone=self.settings.reminder_timezone,
            activities=activities,
            daily_note=daily_note,
            counts=compute_counts(activities),
        )

    def seed_default_checklist(self, target_date: str | None = None) -> TodaySummary:
        """Create default pending manual checklist placeholders if the day is empty."""
        resolved_date = target_date or self.current_local_date()
        existing = self.db.list_activities_by_date(resolved_date)
        if not existing:
            defaults = [
                ("Daily Set: Poll", ActivityCategory.DAILY_SET, 10),
                ("Daily Set: Quiz", ActivityCategory.QUIZ, 30),
                ("Daily Set: Offer / Activity", ActivityCategory.DAILY_SET, 10),
                ("Manual Bing Search Routine", ActivityCategory.OTHER, 90),
            ]
            for title, category, points in defaults:
                self.db.create_activity(
                    activity_date=resolved_date,
                    title=title,
                    category=category.value,
                    status=ActivityStatus.PENDING.value,
                    points_estimate=points,
                    notes="Manual reminder item",
                )
        return self.get_today_summary(resolved_date)

    def get_history(self, days: int = 7) -> HistoryResponse:
        today = datetime.now(self.settings.tz).date()
        start_date = (today - timedelta(days=max(days - 1, 0))).isoformat()
        end_date = today.isoformat()

        rows = self.db.list_activities_range(start_date, end_date)
        by_date: dict[str, list[ActivityRecord]] = {}
        for row in rows:
            act = _row_to_activity(row)
            by_date.setdefault(act.activity_date, []).append(act)

        # Include dates that only have notes within the window
        distinct_dates = set(by_date.keys())
        for d in self.db.list_distinct_activity_dates(limit=days * 2):
            if start_date <= d <= end_date:
                distinct_dates.add(d)

        day_summaries: list[HistoryDaySummary] = []
        total_activities = 0
        completed_activities = 0

        for d in sorted(distinct_dates, reverse=True):
            acts = by_date.get(d, [])
            counts = compute_counts(acts)
            note_row = self.db.get_daily_note(d)
            total_activities += counts.total
            completed_activities += counts.completed
            day_summaries.append(
                HistoryDaySummary(
                    date=d,
                    counts=counts,
                    daily_note=str(note_row["note"]) if note_row is not None else None,
                    activities=acts,
                )
            )

        completion_rate = (
            round((completed_activities / total_activities) * 100.0, 1)
            if total_activities > 0
            else 0.0
        )

        # Calculate current streak backwards from today (or yesterday if today still pending)
        streak = 0
        for offset in range(365):
            check_date = (today - timedelta(days=offset)).isoformat()
            acts = [_row_to_activity(r) for r in self.db.list_activities_by_date(check_date)]
            if not acts:
                if offset == 0:
                    # Today hasn't been logged yet; streak can still continue from yesterday
                    continue
                break
            has_completed = any(a.status == ActivityStatus.COMPLETED for a in acts)
            has_pending = any(a.status == ActivityStatus.PENDING for a in acts)
            if has_completed and not has_pending:
                streak += 1
            elif offset == 0 and has_pending:
                # Today still in progress
                continue
            else:
                break

        return HistoryResponse(
            timezone=self.settings.reminder_timezone,
            days=day_summaries,
            total_days_tracked=len(day_summaries),
            total_activities=total_activities,
            completed_activities=completed_activities,
            completion_rate_percent=completion_rate,
            current_streak_days=streak,
        )
