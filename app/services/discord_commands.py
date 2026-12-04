"""Management command handlers (/status, /today, /history, /help) and Discord Interactions."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app import __version__
from app.config import Settings
from app.database import Database
from app.models import CommandResponse, NotificationType, StatusResponse
from app.services.activity_service import ActivityService
from app.services.discord_notifier import (
    COLOR_INFO,
    COLOR_NEUTRAL,
    COLOR_SUCCESS,
    format_checklist_lines,
)
from app.services.scheduler import ReminderScheduler

logger = logging.getLogger(__name__)

SLASH_COMMAND_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "status",
        "description": "Show Microsoft Rewards Companion service status and schedule",
        "type": 1,
    },
    {
        "name": "today",
        "description": "Show today's manual Microsoft Rewards activity checklist",
        "type": 1,
    },
    {
        "name": "history",
        "description": "Show recent Microsoft Rewards progress history",
        "type": 1,
        "options": [
            {
                "name": "days",
                "description": "Number of past days to display (1-30)",
                "type": 4,
                "required": False,
                "min_value": 1,
                "max_value": 30,
            }
        ],
    },
    {
        "name": "help",
        "description": "Show available Microsoft Rewards Companion commands",
        "type": 1,
    },
]


def verify_discord_signature(
    *,
    public_key_hex: str,
    signature_hex: str,
    timestamp: str,
    raw_body: bytes,
) -> bool:
    """Verify Ed25519 signature sent by Discord Interactions."""
    try:
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        signature = bytes.fromhex(signature_hex)
        message = timestamp.encode("utf-8") + raw_body
        public_key.verify(signature, message)
        return True
    except (ValueError, InvalidSignature):
        return False


class CommandService:
    """Shared implementation for /status, /today, /history, and /help."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        activity_service: ActivityService,
        scheduler: ReminderScheduler,
    ) -> None:
        self.settings = settings
        self.db = db
        self.activity_service = activity_service
        self.scheduler = scheduler

    def build_status(self) -> StatusResponse:
        now_local = datetime.now(self.settings.tz)
        today_str = now_local.date().isoformat()
        summary = self.activity_service.get_today_summary(today_str)
        delivery_row = self.db.get_notification_record(
            today_str, NotificationType.DAILY_REMINDER.value
        )
        sched_row = self.db.get_scheduler_state("daily_reminder")
        next_run = self.scheduler.get_next_run_iso("daily_reminder") or (
            str(sched_row["next_run_at"]) if sched_row and sched_row["next_run_at"] else None
        )

        return StatusResponse(
            service="Microsoft Rewards Companion",
            version=__version__,
            environment=self.settings.environment,
            timezone=self.settings.reminder_timezone,
            current_local_time=now_local.isoformat(),
            reminder_time=self.settings.reminder_time,
            upcoming_lead_minutes=self.settings.upcoming_lead_minutes,
            scheduler_enabled=self.settings.scheduler_enabled,
            scheduler_running=self.scheduler.is_running,
            database_path=self.settings.database_path,
            database_ok=self.db.ping(),
            today_date=today_str,
            today_counts=summary.counts,
            last_daily_reminder_status=(
                str(delivery_row["status"]) if delivery_row is not None else "pending"
            ),
            next_scheduled_run=next_run,
        )

    def handle_status(self) -> tuple[CommandResponse, dict[str, Any]]:
        st = self.build_status()
        summary_text = (
            f"Service v{st.version} ({st.environment}) | DB: {'OK' if st.database_ok else 'ERROR'} | "
            f"Scheduler: {'Running' if st.scheduler_running else 'Stopped'} | "
            f"Today: {st.today_counts.completed}/{st.today_counts.total} completed"
        )
        embed = {
            "title": "📊 Companion Service Status",
            "description": summary_text,
            "color": COLOR_SUCCESS if st.database_ok else 0xE74C3C,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "fields": [
                {"name": "Local Time", "value": st.current_local_time, "inline": False},
                {
                    "name": "Daily Reminder",
                    "value": f"{st.reminder_time} ({st.timezone})",
                    "inline": True,
                },
                {
                    "name": "Today's Reminder",
                    "value": st.last_daily_reminder_status or "pending",
                    "inline": True,
                },
                {
                    "name": "Checklist Progress",
                    "value": f"{st.today_counts.completed}/{st.today_counts.total} completed",
                    "inline": True,
                },
            ],
        }
        return (
            CommandResponse(
                command="/status",
                title="Companion Service Status",
                summary=summary_text,
                data=st.model_dump(),
            ),
            embed,
        )

    def handle_today(self) -> tuple[CommandResponse, dict[str, Any]]:
        summary = self.activity_service.get_today_summary()
        c = summary.counts
        summary_text = (
            f"{summary.date}: {c.completed}/{c.total} completed, "
            f"{c.pending} pending, {c.skipped} skipped."
        )
        fields = [
            {
                "name": f"Checklist ({summary.date})",
                "value": format_checklist_lines(summary),
                "inline": False,
            },
            {
                "name": "Points Estimate",
                "value": f"{c.estimated_points_completed}/{c.estimated_points_total} pts",
                "inline": True,
            },
        ]
        if summary.daily_note and summary.daily_note.note:
            fields.append(
                {
                    "name": "Daily Note",
                    "value": summary.daily_note.note[:1024],
                    "inline": False,
                }
            )
        embed = {
            "title": "📋 Today's Rewards Routine",
            "description": summary_text,
            "color": COLOR_INFO,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "fields": fields,
        }
        return (
            CommandResponse(
                command="/today",
                title="Today's Rewards Routine",
                summary=summary_text,
                data=summary.model_dump(),
            ),
            embed,
        )

    def handle_history(self, days: int = 7) -> tuple[CommandResponse, dict[str, Any]]:
        history = self.activity_service.get_history(days=days)
        lines: list[str] = []
        for day in history.days[:10]:
            c = day.counts
            lines.append(
                f"• **{day.date}**: {c.completed}/{c.total} completed ({c.estimated_points_completed} pts)"
            )
        history_body = "\n".join(lines) if lines else "_No historical records found yet._"
        summary_text = (
            f"Tracked {history.total_days_tracked} day(s), "
            f"{history.completed_activities}/{history.total_activities} completed "
            f"({history.completion_rate_percent}%), current streak: {history.current_streak_days} day(s)."
        )
        embed = {
            "title": f"📅 Rewards Routine History (Last {days} Days)",
            "description": summary_text,
            "color": COLOR_NEUTRAL,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "fields": [
                {"name": "Daily Breakdown", "value": history_body[:1024], "inline": False}
            ],
        }
        return (
            CommandResponse(
                command="/history",
                title="Rewards Routine History",
                summary=summary_text,
                data=history.model_dump(),
            ),
            embed,
        )

    def handle_help(self) -> tuple[CommandResponse, dict[str, Any]]:
        commands = {
            "/status": "Show service health, timezone, schedule, and reminder delivery state.",
            "/today": "Show today's manual Daily Sets, quizzes, activities, and daily note.",
            "/history": "Show previous routine records, completion rate, and streak.",
            "/help": "Show available commands and API endpoints.",
        }
        desc = "\n".join(f"• **`{cmd}`** — {txt}" for cmd, txt in commands.items())
        embed = {
            "title": "ℹ️ Microsoft Rewards Companion Help",
            "description": desc,
            "color": COLOR_INFO,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "fields": [
                {
                    "name": "Compliance Notice",
                    "value": "This companion tracks your routine manually and never automates searches, quizzes, or logins.",
                    "inline": False,
                }
            ],
        }
        return (
            CommandResponse(
                command="/help",
                title="Available Commands",
                summary="Available management commands: /status, /today, /history, /help",
                data={"commands": commands},
            ),
            embed,
        )


async def register_discord_slash_commands(settings: Settings) -> list[dict[str, Any]]:
    """Register global slash commands with Discord if Application ID & Bot Token are set."""
    if not settings.discord_application_id or not settings.discord_bot_token:
        raise ValueError(
            "DISCORD_APPLICATION_ID and DISCORD_BOT_TOKEN are required to register slash commands"
        )
    url = f"https://discord.com/api/v10/applications/{settings.discord_application_id}/commands"
    headers = {
        "Authorization": f"Bot {settings.discord_bot_token.get_secret_value()}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.put(url, headers=headers, json=SLASH_COMMAND_DEFINITIONS)
        response.raise_for_status()
        data = response.json()
        logger.info("Registered Discord slash commands", extra={"count": len(data)})
        return list(data)
