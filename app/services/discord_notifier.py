"""Discord Webhook client with rich embeds, retry handling, and secret redaction."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from app import __version__
from app.config import Settings
from app.logging_config import redact_secrets
from app.models import ActivityCategory, ActivityStatus, TodaySummary

logger = logging.getLogger(__name__)

# Discord embed accent colors
COLOR_INFO = 0x0078D4      # Microsoft Blue
COLOR_SUCCESS = 0x2ECC71   # Green
COLOR_WARNING = 0xF39C12   # Amber
COLOR_ERROR = 0xE74C3C     # Red
COLOR_NEUTRAL = 0x5865F2   # Discord Blurple

_STATUS_EMOJI = {
    ActivityStatus.COMPLETED: "✅",
    ActivityStatus.PENDING: "⏳",
    ActivityStatus.SKIPPED: "⏭️",
}

_CATEGORY_LABEL = {
    ActivityCategory.DAILY_SET: "Daily Set",
    ActivityCategory.QUIZ: "Quiz",
    ActivityCategory.OTHER: "Activity",
}


def format_checklist_lines(summary: TodaySummary, max_items: int = 15) -> str:
    """Format a day's activities into readable markdown lines for embeds."""
    if not summary.activities:
        return (
            "_No manual activities logged for today yet._\n"
            "Add items via the API or seed defaults with `POST /api/v1/today/seed`."
        )

    lines: list[str] = []
    for item in summary.activities[:max_items]:
        emoji = _STATUS_EMOJI.get(item.status, "•")
        cat = _CATEGORY_LABEL.get(item.category, "Activity")
        pts = f" (~{item.points_estimate} pts)" if item.points_estimate > 0 else ""
        lines.append(f"{emoji} **[{cat}]** {item.title}{pts}")

    remaining = len(summary.activities) - max_items
    if remaining > 0:
        lines.append(f"_...and {remaining} more item(s)._")
    return "\n".join(lines)


class DiscordNotifier:
    """Async Discord webhook client with exponential backoff and rate-limit support."""

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._external_client = client is not None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.discord_timeout_seconds)
        )

    async def close(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    def _base_embed(
        self,
        *,
        title: str,
        description: str,
        color: int,
        fields: list[dict[str, Any]] | None = None,
        footer_text: str | None = None,
    ) -> dict[str, Any]:
        embed: dict[str, Any] = {
            "title": title[:256],
            "description": description[:4096],
            "color": color,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "footer": {
                "text": footer_text
                or f"Microsoft Rewards Companion v{__version__} • {self.settings.reminder_timezone}"
            },
        }
        if fields:
            embed["fields"] = fields[:25]
        return embed

    async def send_embed(
        self,
        embed: dict[str, Any],
        *,
        content: str | None = None,
    ) -> tuple[bool, int, str | None]:
        """Deliver a Discord embed with retries and 429 Retry-After handling.

        Returns (success, attempts_made, sanitized_error).
        """
        webhook_url = self.settings.discord_webhook_url.get_secret_value()
        secrets = self.settings.secret_strings()
        payload: dict[str, Any] = {
            "username": "Rewards Companion",
            "embeds": [embed],
        }
        if content:
            payload["content"] = content[:2000]

        max_attempts = self.settings.discord_max_retries
        last_error: str | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                response = await self._client.post(webhook_url, json=payload)

                if 200 <= response.status_code < 300:
                    logger.info(
                        "Discord notification delivered",
                        extra={"attempt": attempt, "status_code": response.status_code},
                    )
                    return True, attempt, None

                if response.status_code == 429:
                    retry_after = self._parse_retry_after(response)
                    last_error = f"Discord rate limited (HTTP 429); retry_after={retry_after:.2f}s"
                    logger.warning(
                        "Discord webhook rate limited",
                        extra={"attempt": attempt, "retry_after_seconds": retry_after},
                    )
                    if attempt < max_attempts:
                        await asyncio.sleep(min(retry_after, 30.0))
                        continue
                    return False, attempt, last_error

                if 500 <= response.status_code < 600:
                    last_error = f"Discord server error HTTP {response.status_code}"
                    logger.warning(
                        "Discord webhook server error; retrying",
                        extra={"attempt": attempt, "status_code": response.status_code},
                    )
                else:
                    # Non-retriable 4xx error
                    body_snippet = redact_secrets(response.text[:200], secrets)
                    last_error = f"Discord rejected payload HTTP {response.status_code}: {body_snippet}"
                    logger.error(
                        "Discord webhook client error",
                        extra={"attempt": attempt, "status_code": response.status_code},
                    )
                    return False, attempt, last_error

            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_error = redact_secrets(
                    f"{type(exc).__name__}: {exc}", secrets
                )
                logger.warning(
                    "Discord webhook transport failure",
                    extra={"attempt": attempt, "error": last_error},
                )

            if attempt < max_attempts:
                delay = self.settings.discord_retry_base_seconds * (2 ** (attempt - 1))
                await asyncio.sleep(min(delay, 30.0))

        return False, max_attempts, last_error

    @staticmethod
    def _parse_retry_after(response: httpx.Response) -> float:
        header_val = response.headers.get("Retry-After")
        if header_val:
            try:
                return max(float(header_val), 0.5)
            except ValueError:
                pass
        try:
            data = response.json()
            if isinstance(data, dict) and "retry_after" in data:
                return max(float(data["retry_after"]), 0.5)
        except Exception:
            pass
        return 2.0

    # ------------------------------------------------------------------
    # Domain Notification Builders
    # ------------------------------------------------------------------
    async def send_daily_reminder(
        self, summary: TodaySummary
    ) -> tuple[bool, int, str | None]:
        """Send the daily routine reminder including today's manual checklist."""
        counts = summary.counts
        fields = [
            {
                "name": f"Today's Checklist ({summary.date})",
                "value": format_checklist_lines(summary),
                "inline": False,
            },
            {
                "name": "Progress",
                "value": f"{counts.completed}/{counts.total} completed • {counts.pending} pending",
                "inline": True,
            },
            {
                "name": "Estimated Points",
                "value": f"{counts.estimated_points_completed}/{counts.estimated_points_total} pts",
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

        embed = self._base_embed(
            title="🔔 Daily Microsoft Rewards Routine Reminder",
            description=(
                "Time for your daily manual Microsoft Rewards check-in! "
                "Open your browser when ready and mark items completed in your companion checklist."
            ),
            color=COLOR_INFO,
            fields=fields,
        )
        return await self.send_embed(embed)

    async def send_activity_checklist(
        self, summary: TodaySummary
    ) -> tuple[bool, int, str | None]:
        """Send an on-demand Activity Checklist embed."""
        counts = summary.counts
        fields = [
            {
                "name": f"Activities for {summary.date}",
                "value": format_checklist_lines(summary),
                "inline": False,
            },
            {
                "name": "Summary",
                "value": (
                    f"✅ Completed: **{counts.completed}** | "
                    f"⏳ Pending: **{counts.pending}** | "
                    f"⏭️ Skipped: **{counts.skipped}**"
                ),
                "inline": False,
            },
        ]
        embed = self._base_embed(
            title="📋 Microsoft Rewards Activity Checklist",
            description="Current manual tracking status for today.",
            color=COLOR_NEUTRAL,
            fields=fields,
        )
        return await self.send_embed(embed)

    async def send_upcoming_activity(
        self, summary: TodaySummary, reminder_time: str, lead_minutes: int
    ) -> tuple[bool, int, str | None]:
        """Send an upcoming scheduled routine notification before reminder_time."""
        counts = summary.counts
        fields = [
            {
                "name": "Scheduled Reminder",
                "value": f"Today at **{reminder_time}** ({self.settings.reminder_timezone})",
                "inline": True,
            },
            {
                "name": "Pending Items",
                "value": f"**{counts.pending}** pending / **{counts.total}** total",
                "inline": True,
            },
        ]
        embed = self._base_embed(
            title=f"⏰ Upcoming Rewards Routine in {lead_minutes} Minutes",
            description="Heads up! Your daily Microsoft Rewards reminder is coming up soon.",
            color=COLOR_WARNING,
            fields=fields,
        )
        return await self.send_embed(embed)

    async def send_delivery_confirmation(
        self, reminder_date: str, attempts: int
    ) -> tuple[bool, int, str | None]:
        """Send a confirmation embed indicating daily reminder delivery succeeded."""
        embed = self._base_embed(
            title="✅ Reminder Delivery Confirmed",
            description=(
                f"Daily reminder for **{reminder_date}** was delivered successfully."
            ),
            color=COLOR_SUCCESS,
            fields=[
                {"name": "Status", "value": "Delivered", "inline": True},
                {"name": "Attempts", "value": str(attempts), "inline": True},
                {
                    "name": "Schedule",
                    "value": f"{self.settings.reminder_time} ({self.settings.reminder_timezone})",
                    "inline": True,
                },
            ],
        )
        return await self.send_embed(embed)

    async def send_startup_notification(
        self, *, scheduler_running: bool
    ) -> tuple[bool, int, str | None]:
        """Notify Discord when the companion service starts."""
        embed = self._base_embed(
            title="🟢 Companion Service Started",
            description="Microsoft Rewards Companion is online and ready.",
            color=COLOR_SUCCESS,
            fields=[
                {"name": "Environment", "value": self.settings.environment, "inline": True},
                {"name": "Run Mode", "value": self.settings.run_mode, "inline": True},
                {
                    "name": "Scheduler",
                    "value": "Active" if scheduler_running else "External / Disabled",
                    "inline": True,
                },
                {
                    "name": "Daily Reminder",
                    "value": f"{self.settings.reminder_time} ({self.settings.reminder_timezone})",
                    "inline": False,
                },
            ],
        )
        return await self.send_embed(embed)

    async def send_shutdown_notification(
        self, *, reason: str = "Graceful container shutdown"
    ) -> tuple[bool, int, str | None]:
        """Notify Discord when the companion service shuts down gracefully."""
        embed = self._base_embed(
            title="🛑 Companion Service Stopping",
            description=reason,
            color=COLOR_WARNING,
            fields=[
                {"name": "Environment", "value": self.settings.environment, "inline": True},
                {"name": "Run Mode", "value": self.settings.run_mode, "inline": True},
            ],
        )
        return await self.send_embed(embed)

    async def send_error_notification(
        self, *, context: str, error_message: str
    ) -> tuple[bool, int, str | None]:
        """Send a sanitized unexpected application error alert to Discord."""
        safe_error = redact_secrets(error_message, self.settings.secret_strings())
        embed = self._base_embed(
            title="🚨 Unexpected Application Error",
            description=f"An error occurred in **{context}**.",
            color=COLOR_ERROR,
            fields=[
                {
                    "name": "Error Summary",
                    "value": f"```{safe_error[:950]}```",
                    "inline": False,
                },
                {"name": "Environment", "value": self.settings.environment, "inline": True},
            ],
        )
        return await self.send_embed(embed)
