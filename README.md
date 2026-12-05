# Microsoft Rewards Companion & Script

This repository combines two components in a single workspace:

1. **Microsoft Rewards Script (`src/`, `scripts/`, `package.json`)** — Merged from [TheNetsky/Microsoft-Rewards-Script](https://github.com/TheNetsky/Microsoft-Rewards-Script) (v5, TypeScript / Node.js >= 24, Patchright browser & API modes, saved sessions, and Control API).
2. **Microsoft Rewards Companion (`app/`, `tests/`, `Dockerfile`, `railway.toml`)** — Python 3.12+ / FastAPI service for Railway scheduling, SQLite checklist/history persistence (`/data/rewards.db`), Discord reminders, and optional slash commands.

---

## Microsoft Rewards Script (Node.js / TypeScript)

Requires **Node.js 24+**. See [docs/SCRIPT_README.md](docs/SCRIPT_README.md), [docs/usage.md](docs/usage.md), and [docs/control-api.md](docs/control-api.md) for full details.

```bash
npm ci
npm run install:browser
npm run build
```

Configure accounts and settings (copying `env.example` -> `.env` and `config.example.json` -> `config.json`), then run:

```bash
npm start         # Run the script (dist/index.js)
npm run api       # Start the Control API server (dist/control-api/server.js)
npm run check     # Build, type-check Control API, ESLint, and Prettier check
```

For Docker Compose deployment of the script, use `compose.yaml` (which builds `Dockerfile.script`):

```bash
docker compose up -d --build
```

---

## Microsoft Rewards Companion (Python / Railway Edition)

A lightweight headless companion service for managing your daily **Microsoft Rewards** routine on **Railway** using Docker, SQLite persistence (`/data/rewards.db`), FastAPI, APScheduler / Railway Cron, and rich Discord notifications.

---

## Features

- **Scheduling (`Asia/Kathmandu` default):** Daily routine reminders + configurable upcoming activity alerts via APScheduler or Railway Cron.
- **Duplicate Prevention:** Persistent SQLite delivery tracking (`notification_deliveries` unique constraint on `(reminder_date, notification_type)`) ensures restarts or cron retries never send duplicate daily notifications.
- **Rich Discord Notifications:** Formatted embeds with UTC ISO-8601 timestamps and status indicators for:
  - Daily reminders & today's activity checklist
  - Upcoming scheduled activity alerts
  - Reminder delivery status confirmations
  - Service startup and graceful shutdown
  - Unexpected application errors (automatically scrubbed of secrets)
- **Manual Activity Tracking:** Track Daily Sets, Quizzes, Other Activities, completion status (`pending` / `completed` / `skipped`), daily notes, completion rates, and streaks.
- **Management Interfaces:**
  - **Authenticated HTTP API** (`/commands/status`, `/commands/today`, `/commands/history`, `/commands/help`, plus `/api/v1/*` CRUD endpoints)
  - **Optional Discord Slash Commands** (`/status`, `/today`, `/history`, `/help`) via an Ed25519-verified HTTP Interactions endpoint (`POST /discord/interactions`)—no persistent Discord Gateway bot needed.
- **Optional Ephemeral Playwright Inspector:** Disabled by default (`INSPECTOR_ENABLED=false`). Zero background browser processes; only launches Chromium on-demand for read-only allowlisted page inspection and immediately stops if a login/verification gate is detected.
- **Security & Reliability:** Startup environment validation, structured JSON logging to `stdout`, automatic secret redaction filter, Discord retry + `429 Retry-After` backoff, graceful shutdown, `/health` check, and automatic hiding of `/docs`, `/redoc`, and `/openapi.json` when `ENVIRONMENT=production`.

> See [DEPLOYMENT_CHECKLIST.md](DEPLOYMENT_CHECKLIST.md) for the complete pre-deploy and post-deploy verification checklist.

---

## Quick Local Setup

1. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .\.venv\Scripts\Activate.ps1
   # macOS/Linux:
   source .venv/bin/activate

   pip install -r requirements-dev.txt
   ```

2. Create your local `.env` from `.env.example`:
   ```bash
   cp .env.example .env
   ```
   Edit `.env` and set:
   - `DISCORD_WEBHOOK_URL` — your Discord channel webhook URL
   - `API_AUTH_TOKEN` — a strong random bearer token (e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`)
   - `DATABASE_PATH=./data/rewards.db` (for local runs without `/data`)

3. Initialize the SQLite database and run the service:
   ```bash
   python -m app.cli init-db
   python -m app.cli run
   ```

4. Run the automated test suite:
   ```bash
   pytest -v
   ```

---

## Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DISCORD_WEBHOOK_URL` | **Yes** | — | Discord Incoming Webhook URL (`https://discord.com/api/webhooks/...`) |
| `API_AUTH_TOKEN` | **Yes** | — | Bearer token (>= 12 chars) for HTTP API authentication |
| `REMINDER_TIME` | No | `09:00` | Daily reminder time in 24-hour `HH:MM` format |
| `REMINDER_TIMEZONE` | No | `Asia/Kathmandu` | IANA timezone name |
| `UPCOMING_LEAD_MINUTES` | No | `30` | Minutes before `REMINDER_TIME` to send upcoming alert (`0` disables) |
| `SCHEDULER_ENABLED` | No | `true` | Enable in-process APScheduler (`false` if using Railway Cron exclusively) |
| `DATABASE_PATH` | No | `/data/rewards.db` | SQLite database file path |
| `RUN_MODE` | No | `worker` | `worker` (FastAPI + APScheduler) or `cron` (single-shot reminder & exit) |
| `PORT` | No | `8000` | HTTP server port (Railway sets `PORT` automatically) |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `LOG_FORMAT` | No | `json` | `json` (recommended for Railway) or `text` |
| `ENVIRONMENT` | No | `production` | Environment label shown in embeds and `/status` |
| `DISCORD_MAX_RETRIES` | No | `3` | Retry attempts for transient Discord webhook failures |
| `DISCORD_RETRY_BASE_SECONDS` | No | `1.5` | Base seconds for exponential backoff |
| `DISCORD_TIMEOUT_SECONDS` | No | `10.0` | HTTP request timeout for Discord webhooks |
| `NOTIFY_ON_STARTUP` | No | `true` | Send Discord embed on service startup |
| `NOTIFY_ON_SHUTDOWN` | No | `true` | Send Discord embed on graceful shutdown |
| `NOTIFY_DELIVERY_CONFIRMATION` | No | `true` | Send confirmation embed after daily reminder succeeds |
| `DISCORD_PUBLIC_KEY` | No | `""` | 64-char hex Ed25519 public key for `/discord/interactions` |
| `DISCORD_APPLICATION_ID` | No | `""` | Discord Application ID (only needed for `register-commands`) |
| `DISCORD_BOT_TOKEN` | No | `""` | Discord Bot Token (only needed for `register-commands`) |
| `INSPECTOR_ENABLED` | No | `false` | Enable on-demand read-only Playwright inspector |
| `INSPECTOR_ALLOWED_HOSTS` | No | `rewards.bing.com,www.bing.com` | Comma-separated allowlist for read-only inspection |
| `INSPECTOR_TIMEOUT_SECONDS` | No | `20` | Page load timeout for on-demand inspection |

---

## Step-by-Step Railway Deployment

### 1. Prepare Your Repository
Push this project to a GitHub repository (ensure `.env` and `*.db` are ignored—never commit secrets).

### 2. Create the Railway Project & Service
1. Go to [Railway](https://railway.app/) and click **New Project → Deploy from GitHub repo**.
2. Select your `microsoft-rewards-companion` repository.
3. Railway automatically detects `railway.toml` and `Dockerfile`.

### 3. Attach a Persistent Volume (`/data`)
1. Open your service in the Railway dashboard → **Volumes** tab (or press `Ctrl/Cmd + K` → **Add Volume**).
2. Set **Mount Path** to:
   ```text
   /data
   ```
3. Confirm `DATABASE_PATH` is `/data/rewards.db` (default). SQLite WAL files and `rewards.db` will now survive container restarts and redeployments.

### 4. Configure Environment Variables
In your Railway service **Variables** tab, add:
- `DISCORD_WEBHOOK_URL` = your Discord webhook URL
- `API_AUTH_TOKEN` = your strong random bearer token
- Optional overrides:
  - `REMINDER_TIME=09:00`
  - `REMINDER_TIMEZONE=Asia/Kathmandu`
  - `UPCOMING_LEAD_MINUTES=30`

### 5. Verify Deployment & Healthcheck
1. Railway builds the Docker image and polls `GET /health`.
2. Verify it returns `200 OK`:
   ```bash
   curl https://<your-app>.up.railway.app/health
   ```
3. Test an authenticated command:
   ```bash
   curl -H "Authorization: Bearer YOUR_API_AUTH_TOKEN" \
        https://<your-app>.up.railway.app/commands/status
   ```

### 6. (Optional) Using Railway Cron Mode Instead of APScheduler
If you prefer Railway's native Cron scheduler for one-shot reminders:
1. Create a second service from the same repo (sharing the `/data` volume or calling the API).
2. Set `RUN_MODE=cron` (or override Start Command to `python -m app.cli run-reminder`).
3. On the main web service, set `SCHEDULER_ENABLED=false` if you only want Railway Cron to trigger reminders.
4. Even if both run, SQLite's `(reminder_date, notification_type)` constraint prevents duplicate notifications.

### 7. (Optional) Enabling Discord Slash Commands (`/status`, `/today`, `/history`, `/help`)
1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications).
2. Set `DISCORD_PUBLIC_KEY`, `DISCORD_APPLICATION_ID`, and `DISCORD_BOT_TOKEN` in Railway Variables.
3. Set the **Interactions Endpoint URL** in Discord Developer Portal to:
   ```text
   https://<your-app>.up.railway.app/discord/interactions
   ```
4. Register the 4 slash commands once:
   ```bash
   python -m app.cli register-commands
   ```

### 9. Running Microsoft-Rewards-Script Headlessly on Railway (No GUI)
Railway builds the unified [Dockerfile](Dockerfile), which bundles Python 3.12, Node.js 24, `dist/`, and Patchright Chromium (`FORCE_HEADLESS=1` is enabled automatically).
1. Attach a Railway Volume at `/data` — both `/data/rewards.db` and the script's `/data/config.json`, `/data/sessions/sessions.db`, and `/data/diagnostics/` persist across redeploys.
2. Add your account variables in Railway Variables (e.g. `ACCOUNT_1_EMAIL`, `ACCOUNT_1_PASSWORD`, optional `ACCOUNT_1_TOTP_SECRET` / `ACCOUNT_1_RECOVERY_EMAIL`, plus `CONFIG_*` overrides such as `CONFIG_REWARDS_MODE=api` or `browser`).
3. Enable scheduled daily runs by setting `SCRIPT_SCHEDULE_ENABLED=true` and `SCRIPT_RUN_TIME=09:05` (or trigger manually via `POST /api/v1/script/run` or `python -m app.cli run-script`).
4. **Passwordless / Passkey / CAPTCHA-gated accounts:** Since Railway has no GUI, run `npm run manual-login -- email@example.com --platform both` locally to create `sessions/sessions.db`, then upload it to Railway:
   ```bash
   curl -X POST -H "Authorization: Bearer YOUR_API_AUTH_TOKEN" \
        --data-binary @sessions/sessions.db \
        https://<your-app>.up.railway.app/api/v1/script/sessions/import
   ```

---

## HTTP API Reference

All `/api/v1/*` and `/commands/*` endpoints require `Authorization: Bearer <API_AUTH_TOKEN>`.

- `GET /health` — Unauthenticated healthcheck (`database`, `scheduler_running`, `timezone`, `version`, `script_ready`)
- `GET /api/v1/script/status` — Node.js, Chromium, config, session DB & active run status
- `POST /api/v1/script/run` — Start a headless `Microsoft-Rewards-Script` run (`202 Accepted`)
- `POST /api/v1/script/stop` — Stop an active script run
- `GET /api/v1/script/logs?tail=100` — View recent secret-redacted script logs
- `POST /api/v1/script/sessions/regenerate` — Regenerate login sessions headlessly (`202 Accepted`)
- `POST /api/v1/script/sessions/import` — Upload a locally-generated `sessions.db` (for passwordless/GUI-only logins) to `/data/sessions/sessions.db`
- `GET /commands/status` — Service status & schedule summary
- `GET /commands/today` — Today's activity checklist & daily note
- `GET /commands/history?days=7` — Historical progress, completion rate & streak
- `GET /commands/help` — Command list
- `POST /api/v1/today/seed` — Add default pending checklist items if today is empty
- `POST /api/v1/activities` — Create a manual activity (`daily_set`, `quiz`, `other`)
- `PATCH /api/v1/activities/{id}` — Update status (`pending`, `completed`, `skipped`), title, points, or notes
- `DELETE /api/v1/activities/{id}` — Delete an activity
- `PUT /api/v1/notes` — Create or update daily routine note
- `POST /api/v1/notifications/checklist` — Send today's checklist embed to Discord now
- `POST /api/v1/reminders/trigger` — Trigger daily reminder check (`{"force": false}`)
- `POST /api/v1/reminders/upcoming` — Trigger upcoming alert check
- `POST /api/v1/inspect` — Optional read-only Playwright inspection
- `POST /discord/interactions` — Ed25519-verified Discord Slash Command endpoint
