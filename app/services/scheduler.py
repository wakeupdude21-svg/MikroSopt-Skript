"""APScheduler service with persistent SQLite idempotency."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from apscheduler.events import EVENT_JOB_ERROR, JobExecutionEvent
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import Settings
from app.database import Database, utc_now_iso
from app.logging_config import redact_secrets
from app.models import NotificationType
from app.services.activity_service import ActivityService
from app.services.discord_notifier import DiscordNotifier

if TYPE_CHECKING:
    from app.services.script_service import ScriptService

logger = logging.getLogger(__name__)


class ReminderScheduler:
    """Coordinates daily and upcoming reminder jobs without duplicate execution."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        activity_service: ActivityService,
        notifier: DiscordNotifier,
        script_service: ScriptService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.activity_service = activity_service
        self.notifier = notifier
        self.script_service = script_service
        self._scheduler: AsyncIOScheduler | None = None

    @property
    def is_running(self) -> bool:
        return bool(self._scheduler and self._scheduler.running)

    def start(self) -> None:
        """Start APScheduler if enabled by configuration."""
        if not self.settings.scheduler_enabled:
            logger.info("Built-in APScheduler disabled via SCHEDULER_ENABLED=false")
            return

        if self._scheduler is not None and self._scheduler.running:
            return

        self._scheduler = AsyncIOScheduler(timezone=self.settings.tz)
        self._scheduler.add_listener(self._on_job_error, EVENT_JOB_ERROR)

        self._scheduler.add_job(
            self.run_daily_reminder,
            trigger=CronTrigger(
                hour=self.settings.reminder_hour,
                minute=self.settings.reminder_minute,
                timezone=self.settings.tz,
            ),
            id="daily_reminder",
            name="Daily Rewards Routine Reminder",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=300,
        )

        upcoming_hm = self.settings.upcoming_hour_minute
        if upcoming_hm is not None:
            up_hour, up_minute = upcoming_hm
            self._scheduler.add_job(
                self.run_upcoming_alert,
                trigger=CronTrigger(
                    hour=up_hour,
                    minute=up_minute,
                    timezone=self.settings.tz,
                ),
                id="upcoming_activity",
                name="Upcoming Rewards Routine Alert",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=300,
            )

        if (
            self.script_service is not None
            and self.settings.script_enabled
            and self.settings.script_schedule_enabled
        ):
            self._scheduler.add_job(
                self.run_scheduled_script,
                trigger=CronTrigger(
                    hour=self.settings.script_run_hour,
                    minute=self.settings.script_run_minute,
                    timezone=self.settings.tz,
                ),
                id="daily_script_run",
                name="Daily Microsoft Rewards Script Run",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=300,
            )

        self._scheduler.start()
        next_run = self.get_next_run_iso("daily_reminder")
        self.db.update_scheduler_state("daily_reminder", next_run_at=next_run)
        logger.info(
            "APScheduler started",
            extra={
                "timezone": self.settings.reminder_timezone,
                "reminder_time": self.settings.reminder_time,
                "next_run": next_run,
            },
        )

    def shutdown(self) -> None:
        """Stop APScheduler gracefully."""
        if self._scheduler is not None and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("APScheduler stopped")

    def get_next_run_iso(self, job_id: str = "daily_reminder") -> str | None:
        if self._scheduler is None:
            return None
        job = self._scheduler.get_job(job_id)
        if job and job.next_run_time:
            return job.next_run_time.isoformat()
        return None

    def _on_job_error(self, event: JobExecutionEvent) -> None:
        err = redact_secrets(str(event.exception), self.settings.secret_strings())
        logger.error(
            "Scheduled job raised an unhandled exception",
            extra={"job_id": event.job_id, "error": err},
        )
        self.db.update_scheduler_state(
            str(event.job_id),
            last_run_at=utc_now_iso(),
            last_status="error",
            last_error=err,
        )

    async def run_daily_reminder(self, *, force: bool = False) -> dict[str, Any]:
        """Execute daily reminder with SQLite-backed duplicate prevention."""
        today_str = self.activity_service.current_local_date()
        notif_type = NotificationType.DAILY_REMINDER.value

        if not force:
            claimed = self.db.claim_notification_slot(today_str, notif_type)
            if not claimed:
                logger.info(
                    "Skipping duplicate daily reminder",
                    extra={"date": today_str},
                )
                return {
                    "status": "skipped_duplicate",
                    "date": today_str,
                    "notification_type": notif_type,
                }

        summary = self.activity_service.get_today_summary(today_str)
        success, attempts, error_message = await self.notifier.send_daily_reminder(summary)

        self.db.record_notification_result(
            today_str,
            notif_type,
            success=success,
            attempts=attempts,
            error_message=error_message,
        )
        self.db.update_scheduler_state(
            "daily_reminder",
            last_run_at=utc_now_iso(),
            last_status="sent" if success else "failed",
            next_run_at=self.get_next_run_iso("daily_reminder"),
            last_error=error_message,
        )

        delivery_confirmed = False
        if success and self.settings.notify_delivery_confirmation:
            confirm_type = NotificationType.DELIVERY_CONFIRMATION.value
            can_confirm = force or self.db.claim_notification_slot(today_str, confirm_type)
            if can_confirm:
                c_ok, c_attempts, c_err = await self.notifier.send_delivery_confirmation(
                    today_str, attempts
                )
                self.db.record_notification_result(
                    today_str,
                    confirm_type,
                    success=c_ok,
                    attempts=c_attempts,
                    error_message=c_err,
                )
                delivery_confirmed = c_ok

        if not success and error_message:
            await self.notifier.send_error_notification(
                context="daily_reminder_job",
                error_message=error_message,
            )

        return {
            "status": "sent" if success else "failed",
            "date": today_str,
            "attempts": attempts,
            "delivery_confirmed": delivery_confirmed,
            "error": error_message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    async def run_upcoming_alert(self, *, force: bool = False) -> dict[str, Any]:
        """Send upcoming routine alert ahead of daily reminder, deduplicated per day."""
        today_str = self.activity_service.current_local_date()
        notif_type = NotificationType.UPCOMING_ACTIVITY.value

        if not force:
            claimed = self.db.claim_notification_slot(today_str, notif_type)
            if not claimed:
                logger.info(
                    "Skipping duplicate upcoming activity alert",
                    extra={"date": today_str},
                )
                return {
                    "status": "skipped_duplicate",
                    "date": today_str,
                    "notification_type": notif_type,
                }

        summary = self.activity_service.get_today_summary(today_str)
        success, attempts, error_message = await self.notifier.send_upcoming_activity(
            summary,
            reminder_time=self.settings.reminder_time,
            lead_minutes=self.settings.upcoming_lead_minutes,
        )

        self.db.record_notification_result(
            today_str,
            notif_type,
            success=success,
            attempts=attempts,
            error_message=error_message,
        )
        self.db.update_scheduler_state(
            "upcoming_activity",
            last_run_at=utc_now_iso(),
            last_status="sent" if success else "failed",
            next_run_at=self.get_next_run_iso("upcoming_activity"),
            last_error=error_message,
        )

        return {
            "status": "sent" if success else "failed",
            "date": today_str,
            "attempts": attempts,
            "error": error_message,
        }

    async def run_scheduled_script(self, *, force: bool = False) -> dict[str, Any]:
        """Run Microsoft-Rewards-Script on schedule with daily deduplication."""
        if self.script_service is None or not self.settings.script_enabled:
            return {"status": "disabled"}

        today_str = self.activity_service.current_local_date()
        slot_type = "script_run"
        if not force and not self.db.claim_notification_slot(today_str, slot_type):
            logger.info("Skipping duplicate daily script run", extra={"date": today_str})
            return {"status": "skipped_duplicate", "date": today_str}

        try:
            result = await self.script_service.run_once(mode="run")
            ok = result.status == "succeeded"
            self.db.record_notification_result(
                today_str,
                slot_type,
                success=ok,
                attempts=1,
                error_message=result.error,
            )
            self.db.update_scheduler_state(
                "daily_script_run",
                last_run_at=utc_now_iso(),
                last_status=result.status,
                next_run_at=self.get_next_run_iso("daily_script_run"),
                last_error=result.error,
            )
            if not ok and result.error:
                await self.notifier.send_error_notification(
                    context="daily_script_run",
                    error_message=result.error,
                )
            return result.model_dump()
        except Exception as exc:
            err = redact_secrets(f"{type(exc).__name__}: {exc}", self.settings.secret_strings())
            self.db.record_notification_result(
                today_str,
                slot_type,
                success=False,
                attempts=1,
                error_message=err,
            )
            await self.notifier.send_error_notification(
                context="daily_script_run",
                error_message=err,
            )
            return {"status": "failed", "date": today_str, "error": err}
