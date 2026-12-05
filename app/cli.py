"""CLI entrypoint for worker service, Railway Cron one-shot runs, DB init, and commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

import uvicorn

from app.config import get_settings
from app.database import Database
from app.logging_config import configure_logging
from app.services.activity_service import ActivityService
from app.services.discord_commands import register_discord_slash_commands
from app.services.discord_notifier import DiscordNotifier
from app.services.inspector import inspect_dashboard_readonly
from app.services.scheduler import ReminderScheduler
from app.services.script_service import ScriptService

logger = logging.getLogger(__name__)


async def _run_cron_once(*, upcoming: bool, force: bool) -> int:
    settings = get_settings()
    configure_logging(
        level=settings.log_level,
        log_format=settings.log_format,
        secrets=settings.secret_strings(),
    )
    db = Database(settings.database_path)
    db.initialize()
    activity_service = ActivityService(db, settings)
    notifier = DiscordNotifier(settings)
    scheduler = ReminderScheduler(settings, db, activity_service, notifier)

    try:
        if upcoming:
            result = await scheduler.run_upcoming_alert(force=force)
        else:
            result = await scheduler.run_daily_reminder(force=force)
        print(json.dumps(result))
        return 0 if result["status"] in {"sent", "skipped_duplicate"} else 1
    finally:
        await notifier.close()
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rewards-companion",
        description="Microsoft Rewards Companion CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("run", help="Start worker API or run cron once depending on RUN_MODE")
    sub.add_parser("serve", help="Run FastAPI + APScheduler worker")
    sub.add_parser("init-db", help="Initialize SQLite database schema")

    cron_parser = sub.add_parser("run-reminder", help="Execute one-shot reminder check")
    cron_parser.add_argument(
        "--upcoming", action="store_true", help="Trigger upcoming alert instead of daily"
    )
    cron_parser.add_argument(
        "--force", action="store_true", help="Bypass daily duplicate check for manual test"
    )

    sub.add_parser("register-commands", help="Register Discord slash commands")

    inspect_parser = sub.add_parser(
        "inspect", help="Run one-off read-only Playwright dashboard inspection"
    )
    inspect_parser.add_argument(
        "--url", default="https://rewards.bing.com/", help="Allowlisted HTTPS URL"
    )

    script_parser = sub.add_parser(
        "run-script", help="Execute one-shot headless Microsoft-Rewards-Script run"
    )
    script_parser.add_argument(
        "--regenerate-sessions",
        action="store_true",
        help="Regenerate saved login sessions instead of running full rewards tasks",
    )

    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command == "init-db":
        configure_logging(settings.log_level, settings.log_format, settings.secret_strings())
        db = Database(settings.database_path)
        db.initialize()
        db.close()
        print(f"Database initialized at {settings.database_path}")
        return 0

    if args.command == "run-reminder":
        return asyncio.run(_run_cron_once(upcoming=args.upcoming, force=args.force))

    if args.command == "register-commands":
        configure_logging(settings.log_level, settings.log_format, settings.secret_strings())
        registered = asyncio.run(register_discord_slash_commands(settings))
        print(json.dumps({"registered": [c["name"] for c in registered]}))
        return 0

    if args.command == "inspect":
        configure_logging(settings.log_level, settings.log_format, settings.secret_strings())
        result = asyncio.run(inspect_dashboard_readonly(args.url, settings))
        print(result.model_dump_json(indent=2))
        return 0

    if args.command == "run-script":
        configure_logging(settings.log_level, settings.log_format, settings.secret_strings())
        db = Database(settings.database_path)
        db.initialize()
        svc = ScriptService(settings, db)
        try:
            mode = "regenerate_sessions" if args.regenerate_sessions else "run"
            result = asyncio.run(svc.run_once(mode=mode))
            print(result.model_dump_json(indent=2))
            return 0 if result.status == "succeeded" else 1
        except KeyboardInterrupt:
            return 130
        finally:
            db.close()

    if args.command == "run" and settings.run_mode == "cron":
        return asyncio.run(_run_cron_once(upcoming=False, force=False))

    # Default: "serve" or "run" with RUN_MODE=worker
    uvicorn.run(
        "app.asgi:app",
        host="0.0.0.0",
        port=settings.port,
        log_level=settings.log_level.lower(),
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
