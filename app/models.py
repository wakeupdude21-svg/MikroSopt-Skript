"""Pydantic domain and API models."""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class ActivityCategory(str, Enum):
    """Category of a manually tracked Microsoft Rewards routine item."""

    DAILY_SET = "daily_set"
    QUIZ = "quiz"
    OTHER = "other"


class ActivityStatus(str, Enum):
    """Completion status of a tracked activity."""

    PENDING = "pending"
    COMPLETED = "completed"
    SKIPPED = "skipped"


class NotificationType(str, Enum):
    """Supported Discord notification event types."""

    DAILY_REMINDER = "daily_reminder"
    UPCOMING_ACTIVITY = "upcoming_activity"
    DELIVERY_CONFIRMATION = "delivery_confirmation"
    STARTUP = "startup"
    SHUTDOWN = "shutdown"
    ERROR = "error"


class ActivityCreate(BaseModel):
    """Payload to create a manually tracked activity item."""

    title: str = Field(..., min_length=1, max_length=200)
    category: ActivityCategory = Field(default=ActivityCategory.OTHER)
    activity_date: date | None = Field(
        default=None, description="Defaults to today in configured timezone"
    )
    points_estimate: int = Field(default=0, ge=0, le=10000)
    notes: str | None = Field(default=None, max_length=1000)
    status: ActivityStatus = Field(default=ActivityStatus.PENDING)


class ActivityUpdate(BaseModel):
    """Payload to update an existing activity item."""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    category: ActivityCategory | None = None
    status: ActivityStatus | None = None
    points_estimate: int | None = Field(default=None, ge=0, le=10000)
    notes: str | None = Field(default=None, max_length=1000)


class ActivityRecord(BaseModel):
    """Persisted activity item."""

    id: int
    activity_date: str
    title: str
    category: ActivityCategory
    status: ActivityStatus
    points_estimate: int
    notes: str | None = None
    created_at: str
    updated_at: str
    completed_at: str | None = None


class DailyNoteUpsert(BaseModel):
    """Payload to set or update daily routine notes."""

    note: str = Field(..., max_length=2000)
    log_date: date | None = Field(default=None)


class DailyNoteRecord(BaseModel):
    """Persisted daily note."""

    log_date: str
    note: str
    updated_at: str


class ActivityCounts(BaseModel):
    """Aggregate counts for a day's checklist."""

    total: int
    completed: int
    pending: int
    skipped: int
    estimated_points_total: int
    estimated_points_completed: int


class TodaySummary(BaseModel):
    """Full summary for a single day's manual checklist."""

    date: str
    timezone: str
    activities: list[ActivityRecord]
    daily_note: DailyNoteRecord | None = None
    counts: ActivityCounts


class HistoryDaySummary(BaseModel):
    """Historical entry for a single date."""

    date: str
    counts: ActivityCounts
    daily_note: str | None = None
    activities: list[ActivityRecord]


class HistoryResponse(BaseModel):
    """Historical progress summary across multiple days."""

    timezone: str
    days: list[HistoryDaySummary]
    total_days_tracked: int
    total_activities: int
    completed_activities: int
    completion_rate_percent: float
    current_streak_days: int


class StatusResponse(BaseModel):
    """Companion service status payload."""

    service: str
    version: str
    environment: str
    timezone: str
    current_local_time: str
    reminder_time: str
    upcoming_lead_minutes: int
    scheduler_enabled: bool
    scheduler_running: bool
    database_path: str
    database_ok: bool
    today_date: str
    today_counts: ActivityCounts
    last_daily_reminder_status: str | None = None
    next_scheduled_run: str | None = None


class HealthResponse(BaseModel):
    """Unauthenticated healthcheck payload for Railway."""

    status: str
    database: str
    scheduler_running: bool
    timezone: str
    version: str
    script_ready: bool = False


class CommandResponse(BaseModel):
    """Unified management command response (/status, /today, /history, /help)."""

    command: str
    title: str
    summary: str
    data: dict[str, Any]


class ReminderTriggerRequest(BaseModel):
    """Optional parameters when manually triggering a reminder check."""

    force: bool = Field(
        default=False,
        description="Only applies to manual testing; scheduled runs never bypass deduplication",
    )


class InspectionRequest(BaseModel):
    """User-directed read-only Playwright inspection request."""

    url: str = Field(default="https://rewards.bing.com/")


class InspectionResult(BaseModel):
    """Read-only inspection output from ephemeral browser session."""

    url: str
    final_url: str
    title: str
    status: str
    auth_required: bool
    headings: list[str]
    visible_items: list[str]
    inspected_at: datetime
    note: str


class ScriptRunRecord(BaseModel):
    """Summary of an active or completed Node.js script execution."""

    run_id: str
    mode: Literal["run", "regenerate_sessions"]
    status: Literal["running", "succeeded", "failed", "stopped", "timed_out"]
    started_at: str
    finished_at: str | None = None
    exit_code: int | None = None
    duration_seconds: float | None = None
    error: str | None = None


class ScriptStatusResponse(BaseModel):
    """Runtime readiness and execution status for Microsoft-Rewards-Script."""

    enabled: bool
    ready: bool
    node_available: bool
    node_version: str | None = None
    dist_built: bool
    chromium_available: bool
    headless_forced: bool
    config_path: str
    config_exists: bool
    session_path: str
    session_db_exists: bool
    accounts_configured: int
    running: bool
    current_run: ScriptRunRecord | None = None
    last_run: ScriptRunRecord | None = None
    issues: list[str] = Field(default_factory=list)


class ScriptRunRequest(BaseModel):
    """Request payload to start a headless Microsoft-Rewards-Script run."""

    mode: Literal["run", "regenerate_sessions"] = Field(default="run")
    args: list[str] = Field(default_factory=list)


class ScriptLogsResponse(BaseModel):
    """Recent redacted log output from the Node.js script runner."""

    running: bool
    run_id: str | None = None
    lines: list[str]
    total_buffered: int
