# Repository Research & Architectural Comparison

This document summarizes our inspection of four existing open-source Microsoft Rewards projects, used strictly as architectural references for designing **Microsoft Rewards Companion — Railway Edition** (a compliant, non-automating routine management companion).

> **Compliance Boundary:** All four reference repositories implement automated point-earning (Bing searches, quizzes, auto-login, or anti-detection). Our project explicitly **excludes** all automated earning, credential storage, login automation, CAPTCHA/MFA bypass, and proxy/fingerprint spoofing.

---

## 1. Repository Overview & Maintenance Status

| Repository | Language | Browser Engine | License | Stars | Archived | Last Pushed (UTC) |
| --- | --- | --- | --- | --- | --- | --- |
| [TheNetsky/Microsoft-Rewards-Script](https://github.com/TheNetsky/Microsoft-Rewards-Script) (`v5` branch) | TypeScript (Node >= 24) | Patchright (Playwright fork) | `GPL-3.0-or-later` | 1,274 | No | 2026-10-31 |
| [klept0/MS-Rewards-Farmer](https://github.com/klept0/MS-Rewards-Farmer) (`master` branch) | Python 3.11 | Selenium (`undetected-chromedriver`) | `MIT` | 357 | **Yes (Archived)** | 2025-12-29 |
| [mgrimace/MicrosoftRewardsFarmer](https://github.com/mgrimace/MicrosoftRewardsFarmer) (`main` branch) | Python 3.11 | Playwright (WebKit) | **None** | 4 | No (Stale) | 2023-06-23 |
| [hei1sme/ms-rewards-automation](https://github.com/hei1sme/ms-rewards-automation) (`main` branch) | Python 3.6+ | Selenium (Microsoft Edge) | `MIT` | 12 | No | 2025-04-25 |

---

## 2. Detailed Technical Comparison

### A. TypeScript vs. Python Implementations
- **`TheNetsky/Microsoft-Rewards-Script` (TypeScript):** Strong type safety (`tsconfig.json`, `zod` schema validation, `eslint`/`prettier`), modular `src/` layout (`browser`, `config`, `control-api`, `core`, `logging`, `network`, `rewards`, `session`, `util`), and a separate HTTP Control API (`tsconfig.control-api.json`). Requires Node 24+ and a TypeScript build step (`tsc`).
- **`klept0`, `mgrimace`, `hei1sme` (Python):** Python is widely used for lightweight scripting and backend services. However, `mgrimace` and `hei1sme` lack strict typing, structured project packaging, or API layers. Using **Python 3.12+ with FastAPI + Pydantic v2** gives us TypeScript/Zod-grade runtime validation and OpenAPI typing without needing a Node.js compile pipeline.

### B. Playwright vs. Selenium
- **Selenium (`klept0`, `hei1sme`):** Depends on matching browser + WebDriver binaries (`chromium-driver` or `EdgeChromiumDriverManager`), fragile X11/display quirks, and synchronous blocking calls.
- **Playwright (`TheNetsky` via Patchright, `mgrimace` via Playwright):** Native async support, self-contained browser management, and reliable context isolation.
- **Our Design Choice:** Our companion does **not** need a continuously running browser. Using **optional, ephemeral Playwright** only when a user explicitly triggers read-only dashboard inspection keeps baseline memory usage minimal (~40–70 MB instead of 400+ MB per Chromium instance) while supporting permitted manual inspection workflows cleanly.

### C. Docker Configurations & Railway Compatibility
- **`TheNetsky`:** Multi-stage `Dockerfile` on `node:24-bookworm-slim` with `tini`, OS `cron`, `tzdata`, `patchright install --with-deps chromium`, and a `HEALTHCHECK` shell script. Designed around Docker Compose with 3 local host bind mounts (`./config`, `./sessions`, `./diagnostics`) and root crontab (`entrypoint.sh`). Works well on VPS/Docker Compose, but Railway prefers single-volume persistence (`/data`), stdout logging, and an HTTP `/health` endpoint.
- **`klept0`:** `python:3.11-slim` installing `chromium`, `chromium-driver`, `cron`, `locales`, and running `/usr/sbin/cron -f` via `docker.sh` (or `RUN_ONCE=true`). Has no HTTP server or `/health` endpoint for Railway web services.
- **`mgrimace`:** `python:3.11-alpine` installing `playwright` WebKit and executing `python main.py --headless` once and exiting. No scheduler, no volume persistence, no healthcheck.
- **`hei1sme`:** No `Dockerfile` at all; built for local desktop execution with Edge installed on the host.

### D. Persistent Browser Profiles & State Storage
- All four reference repos persist state in flat JSON/YAML files or raw browser user-data directories (`./sessions`, `accounts.json`, Edge `User Data`), which are prone to corruption under concurrent writes or container restarts and store sensitive account credentials/cookies.
- **Our Design Choice:** Store zero credentials and zero browser login profiles. Persist structured routine progress, activity checklists, daily notes, and notification idempotency records in **SQLite at `/data/rewards.db`** backed by a **Railway Volume mounted at `/data`** (with WAL mode and foreign keys).

### E. Scheduling Mechanisms
- **`TheNetsky` & `klept0`:** Linux OS `cron` inside the container (`cron -f`), reading `CRON_SCHEDULE` or `schedule.json`. OS `cron` struggles with environment variable propagation (`env > /etc/environment` workaround in `klept0`), lacks native duplicate-run protection across container restarts, and requires root cron daemon management.
- **`hei1sme`:** Uses Python `schedule` (a simple `while True` polling loop in the visible script) or external Windows Task Scheduler/systemd in the headless script.
- **`mgrimace`:** No scheduling at all.
- **Our Design Choice:** Support **both** an in-process **APScheduler** (`AsyncIOScheduler` with `ZoneInfo("Asia/Kathmandu")` default) inside the FastAPI worker **and** a one-shot CLI entrypoint (`python -m app.cli run-reminder`) for **Railway Cron**. Crucially, **SQLite idempotency tracking** (`notification_deliveries` unique constraint on `(reminder_date, notification_type)`) guarantees zero duplicate daily reminders across container restarts or overlapping triggers.

### F. Logging & Error Handling
- **`mgrimace`:** Bare `print(e)` calls.
- **`hei1sme`:** Writes to a local file (`ms_rewards_automation.log`) with `StreamHandler` commented out—container platforms like Railway capture `stdout`/`stderr`, not container-local log files.
- **`klept0` & `TheNetsky`:** Better structured logging and diagnostics folders, though focused on browser scraping retries.
- **Our Design Choice:** Structured JSON logging to `stdout` (with human-readable toggle for local dev), a global `SecretRedactingFilter` that masks webhook URLs, bearer tokens, and bot tokens from all log records, FastAPI global exception handlers, and automatic error notifications to Discord.

### G. Discord Integration Possibilities
- **`TheNetsky`:** Built-in Discord webhook notifications for run summaries/alerts.
- **`klept0`:** Uses `apprise` (`apprise~=1.9.3`), which supports Discord webhooks alongside other providers.
- **`mgrimace` & `hei1sme`:** No Discord or notification integration.
- **Our Design Choice:** A dedicated async `httpx` Discord notification client with rich embeds, ISO timestamps, status indicators, exponential backoff retries, `429 Retry-After` rate-limit handling, **plus** optional Discord Slash Commands (`/status`, `/today`, `/history`, `/help`) via an Ed25519-verified HTTP Interactions webhook (`POST /discord/interactions`)—requiring no persistent Discord Gateway WebSocket—paired with an always-available authenticated HTTP API.

---

## 3. Architectural Takeaways Adopted vs. Rejected

| Concern | Adopted in Companion | Explicitly Rejected |
| --- | --- | --- |
| Runtime & API | Python 3.12+, FastAPI, Pydantic v2 | Untyped scripts (`mgrimace`), Node/TS build pipeline (`TheNetsky`) |
| Browser | Optional, ephemeral Playwright for read-only inspection only | Persistent Chromium/Edge daemons, Selenium WebDrivers, stealth/fingerprint spoofing |
| Persistence | SQLite (`/data/rewards.db`) on Railway Volume `/data` | Flat JSON credential files, browser session cookies |
| Scheduling | APScheduler + Railway Cron CLI + SQLite idempotency | Container root `cron` daemon hacks, unguarded `schedule` loops |
| Notifications | `httpx` Discord embeds + retry/backoff + Interactions commands | Plain text webhooks or missing notifications |
| Security | Env-only secrets, log redaction, zero MS credentials | Storing passwords/TOTP, bypassing MFA/CAPTCHA, proxies |
