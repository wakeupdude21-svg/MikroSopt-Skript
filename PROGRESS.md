# Architecture & Implementation Progress

## 1. System Architecture

**Microsoft Rewards Companion — Railway Edition** is a lightweight, compliant headless service designed for Railway's container runtime and persistent volume model.

```text
+-----------------------------------------------------------------------+
|                    Railway Container (Python 3.12)                    |
|                                                                       |
|  +------------------------+       +--------------------------------+  |
|  | FastAPI Management API |<----->| Discord Interactions Webhook   |  |
|  |  - GET  /health        |       |  - POST /discord/interactions  |  |
|  |  - /api/v1/activities  |       |  - Ed25519 signature verify    |  |
|  |  - /api/v1/notes       |       |  - /status /today /history     |  |
|  |  - /api/v1/commands/*  |       |  - /help                       |  |
|  +-----------+------------+       +--------------------------------+  |
|              |                                                        |
|              v                                                        |
|  +------------------------+       +--------------------------------+  |
|  | Activity & Command Svc |<----->| APScheduler (Asia/Kathmandu)   |  |
|  +-----------+------------+       |  - Daily reminder job          |  |
|              |                    |  - Upcoming activity alert     |  |
|              v                    |  - Duplicate-run prevention    |  |
|  +------------------------+       +---------------+----------------+  |
|  | SQLite Repository      |                       |                   |
|  | (/data/rewards.db)     |                       v                   |
|  |  - activities          |       +--------------------------------+  |
|  |  - daily_notes         |       | Discord Webhook Notifier       |  |
|  |  - reminder_deliveries |       |  - Rich embeds + timestamps    |  |
|  |  - scheduler_state     |       |  - Retry + 429 backoff         |  |
|  +------------------------+       +--------------------------------+  |
|                                                                       |
|  +-----------------------------------------------------------------+  |
|  | Optional Ephemeral Playwright Inspector (On-Demand Only)        |  |
|  |  - Zero background browser processes                            |  |
|  |  - Read-only allowed host check, no login/earning automation    |  |
|  +-----------------------------------------------------------------+  |
+-----------------------------------------------------------------------+
                                    |
                          Railway Volume (/data)
                                    v
                            /data/rewards.db
```

## 2. Module Breakdown

- `app/config.py` — Pydantic `BaseSettings` with startup validation (`DISCORD_WEBHOOK_URL`, `API_AUTH_TOKEN`, `REMINDER_TIME`, `REMINDER_TIMEZONE`, `DATABASE_PATH`), timezone resolution (`Asia/Kathmandu` default), and secret-masking helpers.
- `app/logging_config.py` — Structured JSON/console logging to `stdout` with `SecretRedactingFilter` preventing webhook URLs, tokens, or secrets from ever appearing in logs.
- `app/database.py` — SQLite schema initialization, WAL mode, thread-safe/async-safe connection management, and persistent state tables (`activities`, `daily_notes`, `notification_deliveries`, `scheduler_state`).
- `app/models.py` — Domain & API schemas (`ActivityCategory`, `ActivityStatus`, `ActivityCreate`, `ActivityUpdate`, `DailyNoteUpsert`, `TodaySummary`, `HistoryResponse`, `StatusResponse`).
- `app/services/discord_notifier.py` — Async `httpx` Discord Webhook client building rich embeds for daily reminders, activity checklists, upcoming reminders, delivery status, startup/shutdown, and unexpected errors, with exponential backoff and `429 Retry-After` handling.
- `app/services/activity_service.py` — Manual tracking business logic for daily sets, quizzes, general activities, completion toggles, daily notes, streaks, and historical queries.
- `app/services/scheduler.py` — APScheduler (`AsyncIOScheduler`) managing daily reminder & upcoming activity jobs in `Asia/Kathmandu` (or configured TZ), backed by SQLite idempotency checks so container restarts or cron retries never duplicate deliveries.
- `app/services/discord_commands.py` — Shared `/status`, `/today`, `/history`, `/help` command engine used by both the authenticated HTTP API and Discord Slash Command Interactions (with Ed25519 signature verification).
- `app/services/inspector.py` — Optional, on-demand Playwright dashboard inspector (`INSPECTOR_ENABLED`) with strict host allowlisting, zero background browser daemon, immediate browser shutdown, and automatic abort if login/MFA/CAPTCHA is encountered.
- `app/main.py` — FastAPI application, lifespan lifecycle (DB init, startup/shutdown notifications, scheduler start/stop), bearer auth dependency, health check, and global error handler.
- `app/cli.py` — CLI entrypoint supporting `init-db`, `run-reminder` (Railway Cron one-shot mode), `register-commands` (Discord slash commands), and `inspect` (manual dashboard inspection).

## 3. Implementation Checklist

- [x] Inspect 4 reference GitHub repositories (`RESEARCH.md`)
- [x] Document system architecture (`PROGRESS.md`)
- [x] Implement configuration, logging, models, and SQLite persistence
- [x] Implement Discord notifier, activity service, scheduler, and command handlers
- [x] Implement FastAPI API, optional Playwright inspector, and CLI
- [x] Create `Dockerfile`, `railway.toml`, `.env.example`, and `README.md`
- [x] Run automated test suite and verify all checks pass (21/21 passed via `pytest -v`, `pip check` clean, `compileall` clean, plus live worker & cron smoke tests)
- [x] Complete final production readiness audit and create `DEPLOYMENT_CHECKLIST.md`
- [ ] Verify Docker build on a Docker-enabled host or Railway build runner (Docker CLI / daemon is not installed on this Windows host)

## 4. Audit Fixes Applied

1. **Atomic Multi-Process Notification Slot Claiming (`app/database.py`):** Replaced `SELECT` + `INSERT` in `claim_notification_slot` with atomic `INSERT OR IGNORE` + conditional `UPDATE ... WHERE status = 'failed'`, eliminating race conditions if worker and cron processes share `/data/rewards.db`.
2. **Production Debug Endpoint Hardening (`app/main.py`):** Disabled `/docs`, `/redoc`, and `/openapi.json` when `ENVIRONMENT=production`.
3. **Inspector Redirect & Missing Binary Handling (`app/services/inspector.py`, `app/main.py`):** Rejected embedded credentials in inspection URLs, validated post-redirect `final_host` against allowed hosts or Microsoft auth walls, and returned HTTP `503` cleanly if Chromium is not installed.
4. **Query Date & Interaction Input Validation (`app/main.py`):** Typed `target_date` query params as `date | None` (`422` on invalid dates) and guarded malformed JSON/option values on `/discord/interactions`.
5. **Webhook Token Redaction with Query Params (`app/config.py`):** Extracted webhook token from `urlparse(webhook).path` so `?thread_id=...` query parameters never alter the extracted secret token.
6. **Reverse Proxy Headers & Dead Variable Cleanup (`app/cli.py`, `app/services/activity_service.py`):** Enabled `proxy_headers=True` / `forwarded_allow_ips="*"` in Uvicorn for Railway's TLS proxy and removed an unused `cursor_date` assignment.
