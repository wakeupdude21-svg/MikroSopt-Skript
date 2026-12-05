# Railway Deployment Checklist — Microsoft Rewards Companion

Use this checklist before and immediately after deploying **Microsoft Rewards Companion** to Railway.

---

## 1. Pre-Deployment Repository & Security Checks

- [ ] Verify `.env`, `*.db`, `*.db-wal`, `*.db-shm`, and `.venv/` are **not** tracked by Git (`.gitignore` and `.dockerignore` exclude them).
- [ ] Verify no real Discord webhook URLs, bearer tokens, bot tokens, or Microsoft account credentials appear anywhere in committed files.
- [ ] Verify automated tests pass locally:
  ```bash
  python -m compileall -q app tests
  pip check
  pytest -v
  ```

---

## 2. Railway Project & Docker Build Configuration

- [ ] Create a Railway service connected to your GitHub repository.
- [ ] Confirm `railway.toml` is present at the repo root:
  - `builder = "DOCKERFILE"`
  - `dockerfilePath = "Dockerfile"`
  - `startCommand = "python -m app.cli run"`
  - `healthcheckPath = "/health"`
  - `healthcheckTimeout = 60`
  - `restartPolicyType = "ON_FAILURE"`
- [ ] Confirm `Dockerfile` runtime settings:
  - Unified multi-stage image: `node:24-bookworm-slim` (builds `dist/`) + `python:3.12-slim-bookworm` runtime with Node 24 and Patchright Chromium (`INSTALL_SCRIPT_BROWSER=true`, `FORCE_HEADLESS=1`).
  - `INSTALL_PLAYWRIGHT=false` by default for the optional Python `/api/v1/inspect` browser.
  - App binds to `0.0.0.0` on `$PORT`.

---

## 3. Railway Persistent Volume Setup

- [ ] Open your Railway service → **Volumes** → **Add Volume**.
- [ ] Set **Mount Path** to exact path:
  ```text
  /data
  ```
- [ ] Confirm `DATABASE_PATH=/data/rewards.db`.
- [ ] Note on permissions: The container runs as root by default so Railway's `/data` volume mount is writable out of the box. Do not switch to an unprivileged UID without setting `RAILWAY_RUN_UID=0` or adjusting volume ownership.
- [ ] Note on scaling: Keep **Replica Count = 1**. SQLite on a single Railway Volume is designed for single-writer worker containers.

---

## 4. Required & Recommended Environment Variables

Set these in the Railway service **Variables** tab:

### Required
| Variable | Verified Value / Format | Purpose |
| --- | --- | --- |
| `DISCORD_WEBHOOK_URL` | `https://discord.com/api/webhooks/<id>/<token>` | Channel webhook for embeds (never a placeholder) |
| `API_AUTH_TOKEN` | Random ≥12 char string (`secrets.token_urlsafe(32)`) | Bearer token for `/api/v1/*` and `/commands/*` |

### Core Worker Production Defaults (Verify Each)
| Variable | Expected Value | Purpose |
| --- | --- | --- |
| `RUN_MODE` | `worker` | Runs FastAPI + APScheduler continuously |
| `SCHEDULER_ENABLED` | `true` | Enables daily & upcoming scheduled jobs |
| `DATABASE_PATH` | `/data/rewards.db` | Stores SQLite DB inside the `/data` Railway Volume |
| `REMINDER_TIMEZONE` | `Asia/Kathmandu` | Default IANA timezone for schedules & dates |
| `REMINDER_TIME` | `09:00` | Daily reminder time (`HH:MM`, 24-hour) |
| `UPCOMING_LEAD_MINUTES` | `30` | Minutes prior to `REMINDER_TIME` for upcoming alert (`0` disables) |
| `INSPECTOR_ENABLED` | `false` | Keeps Playwright inspector disabled by default |
| `ENVIRONMENT` | `production` | Disables unauthenticated `/docs`, `/redoc`, `/openapi.json` |
| `LOG_FORMAT` | `json` | Single-line structured JSON logs with secret redaction |
| `LOG_LEVEL` | `INFO` | Standard runtime verbosity |

### Optional (Discord Slash Commands)
- `DISCORD_PUBLIC_KEY` (64-char hex Ed25519 key)
- `DISCORD_APPLICATION_ID`
- `DISCORD_BOT_TOKEN`

---

## 5. Alternative: Railway Cron Service Notes

If deploying an additional one-shot Railway Cron service instead of APScheduler:
- Set `RUN_MODE=cron` (or override Start Command to `python -m app.cli run-reminder`).
- On the web API service, set `SCHEDULER_ENABLED=false` so only Railway Cron triggers reminders.
- Disable HTTP healthcheck on a pure Cron service in Railway if no web server runs in `cron` mode.
- Both modes share SQLite's `UNIQUE(reminder_date, notification_type)` delivery lock, preventing duplicate notifications.

---

## 6. Post-Deployment Verification

1. **Check Railway Deploy Logs**:
   - Confirm JSON logs show `SQLite database initialized` at `/data/rewards.db` and `APScheduler started` in `Asia/Kathmandu`.
   - Confirm zero webhook URLs or bearer tokens appear in logs.
   - Confirm startup embed arrived in Discord (if `NOTIFY_ON_STARTUP=true`).
2. **Verify Public Healthcheck**:
   ```bash
   curl -fsS https://<your-app>.up.railway.app/health
   ```
   Expected: HTTP `200` with `"status":"ok","database":"ok","scheduler_running":true,"timezone":"Asia/Kathmandu"`.
3. **Verify Debug Endpoints Are Disabled in Production**:
   ```bash
   curl -i https://<your-app>.up.railway.app/docs
   ```
   Expected: HTTP `404`.
4. **Verify Authentication Enforcement**:
   ```bash
   curl -i https://<your-app>.up.railway.app/commands/status
   ```
   Expected: HTTP `401`.
5. **Verify Authenticated Command & Persistence Across Restart**:
   ```bash
   curl -H "Authorization: Bearer <API_AUTH_TOKEN>" \
        https://<your-app>.up.railway.app/commands/status
   ```
   Create a test activity via `POST /api/v1/activities`, trigger a Railway service restart, and confirm `GET /commands/today` still returns the persisted activity from `/data/rewards.db`.
