"""FastAPI application factory, lifecycle management, and HTTP routes."""

from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import __version__
from app.config import Settings, get_settings
from app.database import Database
from app.logging_config import configure_logging, redact_secrets
from app.models import (
    ActivityCreate,
    ActivityRecord,
    ActivityUpdate,
    CommandResponse,
    DailyNoteRecord,
    DailyNoteUpsert,
    HealthResponse,
    HistoryResponse,
    InspectionRequest,
    InspectionResult,
    ReminderTriggerRequest,
    StatusResponse,
    TodaySummary,
)
from app.services.activity_service import ActivityService
from app.services.discord_commands import CommandService, verify_discord_signature
from app.services.discord_notifier import DiscordNotifier
from app.services.inspector import (
    DisallowedUrlError,
    InspectorDisabledError,
    InspectorUnavailableError,
    inspect_dashboard_readonly,
)
from app.services.scheduler import ReminderScheduler

logger = logging.getLogger(__name__)
_bearer_scheme = HTTPBearer(auto_error=False)


def create_app(
    settings: Settings | None = None,
    notifier: DiscordNotifier | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    configure_logging(
        level=resolved_settings.log_level,
        log_format=resolved_settings.log_format,
        secrets=resolved_settings.secret_strings(),
    )

    db = Database(resolved_settings.database_path)
    activity_service = ActivityService(db, resolved_settings)
    discord_notifier = notifier or DiscordNotifier(resolved_settings)
    scheduler = ReminderScheduler(
        resolved_settings, db, activity_service, discord_notifier
    )
    command_service = CommandService(
        resolved_settings, db, activity_service, scheduler
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.initialize()
        scheduler.start()
        if resolved_settings.notify_on_startup:
            try:
                await discord_notifier.send_startup_notification(
                    scheduler_running=scheduler.is_running
                )
            except Exception as exc:
                logger.warning(
                    "Failed to deliver startup notification",
                    extra={"error": str(exc)},
                )
        try:
            yield
        finally:
            scheduler.shutdown()
            if resolved_settings.notify_on_shutdown:
                try:
                    await discord_notifier.send_shutdown_notification()
                except Exception as exc:
                    logger.warning(
                        "Failed to deliver shutdown notification",
                        extra={"error": str(exc)},
                    )
            await discord_notifier.close()
            db.close()

    is_prod = resolved_settings.environment.strip().lower() == "production"
    app = FastAPI(
        title="Microsoft Rewards Companion",
        version=__version__,
        description=(
            "Compliant headless companion service for manual Microsoft Rewards "
            "routine tracking, reminders, and Discord status reporting."
        ),
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
        lifespan=lifespan,
    )

    app.state.settings = resolved_settings
    app.state.db = db
    app.state.activity_service = activity_service
    app.state.notifier = discord_notifier
    app.state.scheduler = scheduler
    app.state.command_service = command_service

    def require_bearer_auth(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> None:
        expected = resolved_settings.api_auth_token.get_secret_value()
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing bearer authorization token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not secrets.compare_digest(credentials.credentials, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authorization token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.exception_handler(Exception)
    async def global_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        safe_err = redact_secrets(
            f"{type(exc).__name__}: {exc}", resolved_settings.secret_strings()
        )
        logger.exception(
            "Unhandled HTTP exception",
            extra={"path": request.url.path, "error": safe_err},
        )
        try:
            await discord_notifier.send_error_notification(
                context=f"HTTP {request.method} {request.url.path}",
                error_message=safe_err,
            )
        except Exception:
            pass
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error"},
        )

    # ------------------------------------------------------------------
    # Public Health Endpoint (Railway Healthcheck)
    # ------------------------------------------------------------------
    @app.get("/health", response_model=HealthResponse, tags=["health"])
    def health_check() -> JSONResponse:
        db_ok = db.ping()
        payload = HealthResponse(
            status="ok" if db_ok else "degraded",
            database="ok" if db_ok else "error",
            scheduler_running=scheduler.is_running,
            timezone=resolved_settings.reminder_timezone,
            version=__version__,
        )
        http_code = (
            status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        return JSONResponse(status_code=http_code, content=payload.model_dump())

    # ------------------------------------------------------------------
    # Management Commands (/status, /today, /history, /help)
    # ------------------------------------------------------------------
    @app.get(
        "/api/v1/status",
        response_model=StatusResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    def api_status() -> StatusResponse:
        return command_service.build_status()

    @app.get(
        "/api/v1/today",
        response_model=TodaySummary,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    def api_today(target_date: date | None = Query(default=None)) -> TodaySummary:
        return activity_service.get_today_summary(
            target_date.isoformat() if target_date else None
        )

    @app.get(
        "/api/v1/history",
        response_model=HistoryResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    def api_history(days: int = Query(default=7, ge=1, le=90)) -> HistoryResponse:
        return activity_service.get_history(days=days)

    @app.get(
        "/commands/status",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    @app.get(
        "/api/v1/commands/status",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    def command_status() -> CommandResponse:
        resp, _ = command_service.handle_status()
        return resp

    @app.get(
        "/commands/today",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    @app.get(
        "/api/v1/commands/today",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    def command_today() -> CommandResponse:
        resp, _ = command_service.handle_today()
        return resp

    @app.get(
        "/commands/history",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    @app.get(
        "/api/v1/commands/history",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    def command_history(days: int = Query(default=7, ge=1, le=30)) -> CommandResponse:
        resp, _ = command_service.handle_history(days=days)
        return resp

    @app.get(
        "/commands/help",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    @app.get(
        "/api/v1/commands/help",
        response_model=CommandResponse,
        dependencies=[Depends(require_bearer_auth)],
        tags=["commands"],
    )
    def command_help() -> CommandResponse:
        resp, _ = command_service.handle_help()
        return resp

    # ------------------------------------------------------------------
    # Manual Activity Tracking & Daily Notes
    # ------------------------------------------------------------------
    @app.post(
        "/api/v1/today/seed",
        response_model=TodaySummary,
        dependencies=[Depends(require_bearer_auth)],
        tags=["activities"],
    )
    def seed_today(target_date: date | None = Query(default=None)) -> TodaySummary:
        return activity_service.seed_default_checklist(
            target_date.isoformat() if target_date else None
        )

    @app.post(
        "/api/v1/activities",
        response_model=ActivityRecord,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_bearer_auth)],
        tags=["activities"],
    )
    def create_activity(payload: ActivityCreate) -> ActivityRecord:
        return activity_service.create_activity(payload)

    @app.patch(
        "/api/v1/activities/{activity_id}",
        response_model=ActivityRecord,
        dependencies=[Depends(require_bearer_auth)],
        tags=["activities"],
    )
    def update_activity(
        activity_id: int, payload: ActivityUpdate
    ) -> ActivityRecord:
        updated = activity_service.update_activity(activity_id, payload)
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Activity {activity_id} not found",
            )
        return updated

    @app.delete(
        "/api/v1/activities/{activity_id}",
        dependencies=[Depends(require_bearer_auth)],
        tags=["activities"],
    )
    def delete_activity(activity_id: int) -> dict[str, Any]:
        deleted = activity_service.delete_activity(activity_id)
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Activity {activity_id} not found",
            )
        return {"deleted": True, "id": activity_id}

    @app.put(
        "/api/v1/notes",
        response_model=DailyNoteRecord,
        dependencies=[Depends(require_bearer_auth)],
        tags=["notes"],
    )
    def upsert_note(payload: DailyNoteUpsert) -> DailyNoteRecord:
        return activity_service.upsert_daily_note(payload)

    # ------------------------------------------------------------------
    # Manual Notification & Reminder Triggers (Railway Cron / On-Demand)
    # ------------------------------------------------------------------
    @app.post(
        "/api/v1/notifications/checklist",
        dependencies=[Depends(require_bearer_auth)],
        tags=["notifications"],
    )
    async def send_checklist_now(
        target_date: date | None = Query(default=None),
    ) -> dict[str, Any]:
        summary = activity_service.get_today_summary(
            target_date.isoformat() if target_date else None
        )
        ok, attempts, err = await discord_notifier.send_activity_checklist(summary)
        return {"sent": ok, "attempts": attempts, "error": err, "date": summary.date}

    @app.post(
        "/api/v1/reminders/trigger",
        dependencies=[Depends(require_bearer_auth)],
        tags=["scheduler"],
    )
    async def trigger_daily_reminder(
        payload: ReminderTriggerRequest | None = None,
    ) -> dict[str, Any]:
        force = payload.force if payload else False
        return await scheduler.run_daily_reminder(force=force)

    @app.post(
        "/api/v1/reminders/upcoming",
        dependencies=[Depends(require_bearer_auth)],
        tags=["scheduler"],
    )
    async def trigger_upcoming_alert(
        payload: ReminderTriggerRequest | None = None,
    ) -> dict[str, Any]:
        force = payload.force if payload else False
        return await scheduler.run_upcoming_alert(force=force)

    # ------------------------------------------------------------------
    # Optional User-Directed Playwright Inspection
    # ------------------------------------------------------------------
    @app.post(
        "/api/v1/inspect",
        response_model=InspectionResult,
        dependencies=[Depends(require_bearer_auth)],
        tags=["inspector"],
    )
    async def inspect_dashboard(payload: InspectionRequest) -> InspectionResult:
        try:
            return await inspect_dashboard_readonly(payload.url, resolved_settings)
        except InspectorDisabledError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from exc
        except InspectorUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        except DisallowedUrlError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc

    # ------------------------------------------------------------------
    # Discord Interactions Endpoint (Slash Commands via HTTP Webhook)
    # ------------------------------------------------------------------
    @app.post("/discord/interactions", tags=["discord"])
    async def discord_interactions(
        request: Request,
        x_signature_ed25519: str | None = Header(default=None),
        x_signature_timestamp: str | None = Header(default=None),
    ) -> JSONResponse:
        if not resolved_settings.discord_public_key:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Discord Interactions are not configured (DISCORD_PUBLIC_KEY unset)",
            )
        if not x_signature_ed25519 or not x_signature_timestamp:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Discord signature headers",
            )

        raw_body = await request.body()
        valid = verify_discord_signature(
            public_key_hex=resolved_settings.discord_public_key,
            signature_hex=x_signature_ed25519,
            timestamp=x_signature_timestamp,
            raw_body=raw_body,
        )
        if not valid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Discord request signature",
            )

        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Malformed JSON payload",
            ) from exc
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Interaction payload must be a JSON object",
            )
        interaction_type = body.get("type")

        # Type 1: PING verification
        if interaction_type == 1:
            return JSONResponse(content={"type": 1})

        # Type 2: APPLICATION_COMMAND
        if interaction_type == 2:
            data = body.get("data") or {}
            cmd_name = str(data.get("name", "")).lower()
            options = {
                opt.get("name"): opt.get("value")
                for opt in (data.get("options") or [])
                if isinstance(opt, dict)
            }

            if cmd_name == "status":
                _, embed = command_service.handle_status()
            elif cmd_name == "today":
                _, embed = command_service.handle_today()
            elif cmd_name == "history":
                try:
                    days = int(options.get("days") or 7)
                except (TypeError, ValueError):
                    days = 7
                _, embed = command_service.handle_history(days=max(1, min(days, 30)))
            else:
                _, embed = command_service.handle_help()

            return JSONResponse(
                content={
                    "type": 4,
                    "data": {
                        "embeds": [embed],
                        "flags": 64,  # Ephemeral reply to invoking user
                    },
                }
            )

        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Unsupported Discord interaction type"},
        )

    return app
