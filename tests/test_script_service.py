"""Tests for headless Microsoft-Rewards-Script integration and Railway compatibility."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.database import Database
from app.main import create_app
from app.services.activity_service import ActivityService
from app.services.discord_notifier import DiscordNotifier
from app.services.scheduler import ReminderScheduler
from app.services.script_service import ScriptService
from tests.conftest import make_mock_client


def _auth_headers(settings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.api_auth_token.get_secret_value()}"}


def test_script_runtime_files_and_headless_config(tmp_path: Path, make_settings, monkeypatch):
    data_dir = tmp_path / "railway_data"
    settings = make_settings(script_data_dir=str(data_dir), script_headless=True)
    db = Database(settings.database_path)
    db.initialize()
    try:
        svc = ScriptService(settings, db)
        cfg_path = svc.ensure_runtime_files()
        assert cfg_path == data_dir / "config.json"
        assert cfg_path.is_file()
        assert (data_dir / "sessions").is_dir()
        assert (data_dir / "diagnostics").is_dir()

        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert parsed["headless"] is True
        assert parsed["sessionPath"] == str(data_dir / "sessions")

        monkeypatch.setenv("ACCOUNT_1_EMAIL", "user@example.com")
        monkeypatch.setenv("ACCOUNT_1_PASSWORD", "super-secret-password-999")
        env = svc.build_subprocess_env()
        assert env["FORCE_HEADLESS"] == "1"
        assert env["TZ"] == "Asia/Kathmandu"
        assert env["SCRIPT_CONFIG_PATH"] == str(cfg_path)
        assert env["CONFIG_DISCORD_ENABLED"] == "true"

        # Verify Node.js actually resolves SCRIPT_CONFIG_PATH & headless Linux runtime
        node_check = subprocess.run(
            [
                "node",
                "-e",
                (
                    "const { loadConfig } = require('./dist/config/Load.js');"
                    "const { resolveBrowserRuntime } = require('./dist/browser/BrowserRuntime.js');"
                    "const cfg = loadConfig();"
                    "const rt = resolveBrowserRuntime({"
                    "  configuredHeadless: cfg.headless,"
                    "  ignoreCertificateErrors: false,"
                    "  platform: 'linux',"
                    "  env: { FORCE_HEADLESS: process.env.FORCE_HEADLESS },"
                    "  runningAsRoot: true"
                    "});"
                    "console.log(JSON.stringify({ sessionPath: cfg.sessionPath, rt }));"
                ),
            ],
            cwd=str(svc.project_root),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        out = json.loads(node_check.stdout.strip().splitlines()[-1])
        assert out["sessionPath"] == str(data_dir / "sessions")
        assert out["rt"]["headless"] is True
        assert out["rt"]["sandboxDisabled"] is True
        assert "--no-sandbox" in out["rt"]["args"]
        assert "--disable-dev-shm-usage" in out["rt"]["args"]

        # Secret redaction removes account passwords & webhook URLs
        redacted = svc._redact(
            f"login failed with super-secret-password-999 and {settings.discord_webhook_url.get_secret_value()}"
        )
        assert "super-secret-password-999" not in redacted
        assert "test-webhook-token-123456" not in redacted
    finally:
        db.close()


def test_script_api_status_logs_and_session_import(tmp_path: Path, make_settings, monkeypatch):
    data_dir = tmp_path / "data"
    settings = make_settings(script_data_dir=str(data_dir), script_headless=True)
    client = make_mock_client(lambda req: httpx.Response(204))
    notifier = DiscordNotifier(settings, client=client)
    app = create_app(settings=settings, notifier=notifier)
    headers = _auth_headers(settings)
    monkeypatch.setenv("ACCOUNT_1_EMAIL", "user@example.com")

    with TestClient(app) as tc:
        # Unauthenticated requests rejected
        assert tc.get("/api/v1/script/status").status_code == 401
        assert tc.post("/api/v1/script/run").status_code == 401

        status_resp = tc.get("/api/v1/script/status", headers=headers)
        assert status_resp.status_code == 200
        body = status_resp.json()
        assert body["enabled"] is True
        assert body["node_available"] is True
        assert body["dist_built"] is True
        assert body["headless_forced"] is True
        assert body["accounts_configured"] == 1
        assert body["config_exists"] is True

        # Reject invalid session upload
        bad_upload = tc.post(
            "/api/v1/script/sessions/import",
            headers=headers,
            content=b"not-a-sqlite-file",
        )
        assert bad_upload.status_code == 400

        # Reject SQLite file missing 'sessions' table
        wrong_db_path = tmp_path / "wrong.db"
        conn = sqlite3.connect(wrong_db_path)
        conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
        conn.close()
        missing_table = tc.post(
            "/api/v1/script/sessions/import",
            headers=headers,
            content=wrong_db_path.read_bytes(),
        )
        assert missing_table.status_code == 400

        # Accept valid sessions.db
        valid_db_path = tmp_path / "valid_sessions.db"
        conn = sqlite3.connect(valid_db_path)
        conn.execute(
            "CREATE TABLE sessions (email TEXT NOT NULL, platform TEXT NOT NULL, storage_state TEXT, fingerprint TEXT, updated_at INTEGER NOT NULL, PRIMARY KEY (email, platform))"
        )
        conn.execute(
            "INSERT INTO sessions (email, platform, storage_state, fingerprint, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("user@example.com", "desktop", "{}", None, 1700000000),
        )
        conn.commit()
        conn.close()

        # Pre-create stale WAL/SHM sidecar files to ensure import cleans them up
        sessions_dir = data_dir / "sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        (sessions_dir / "sessions.db-wal").write_bytes(b"stale-wal-bytes")
        (sessions_dir / "sessions.db-shm").write_bytes(b"stale-shm-bytes")

        ok_upload = tc.post(
            "/api/v1/script/sessions/import",
            headers=headers,
            content=valid_db_path.read_bytes(),
        )
        assert ok_upload.status_code == 200
        assert ok_upload.json()["imported"] is True
        assert ok_upload.json()["sessions_count"] == 1
        assert (sessions_dir / "sessions.db").is_file()
        assert not (sessions_dir / "sessions.db-wal").exists()
        assert not (sessions_dir / "sessions.db-shm").exists()

        # Logs endpoint returns clean structure
        logs_resp = tc.get("/api/v1/script/logs?tail=50", headers=headers)
        assert logs_resp.status_code == 200
        assert logs_resp.json()["running"] is False


@pytest.mark.asyncio
async def test_script_run_concurrency_and_stop(tmp_path: Path, make_settings):
    data_dir = tmp_path / "data"
    fake_root = tmp_path / "repo"
    (fake_root / "dist" / "session").mkdir(parents=True)
    (fake_root / "config.example.json").write_text('{"headless": false, "sessionPath": "sessions"}')
    # Long-running Node script that prints a line and waits for SIGTERM
    (fake_root / "dist" / "index.js").write_text(
        "console.log('BOT_STARTED');\n"
        "process.on('SIGTERM', () => { console.log('BOT_SIGTERM'); process.exit(0); });\n"
        "setInterval(() => {}, 1000);\n"
    )
    (fake_root / "dist" / "session" / "RegenerateSessions.js").write_text("console.log('REGEN');\n")

    settings = make_settings(script_data_dir=str(data_dir), script_headless=True)
    db = Database(settings.database_path)
    db.initialize()
    try:
        svc = ScriptService(settings, db, project_root=fake_root)
        run1 = await svc.start_run(mode="run")
        assert run1.status == "running"
        assert svc.is_running is True

        # Concurrent run must fail with ScriptAlreadyRunningError
        from app.services.script_service import ScriptAlreadyRunningError

        with pytest.raises(ScriptAlreadyRunningError):
            await svc.start_run(mode="run")

        # Wait briefly for stdout line
        for _ in range(25):
            if any("BOT_STARTED" in line for line in svc.get_logs().lines):
                break
            await asyncio.sleep(0.05)
        assert any("BOT_STARTED" in line for line in svc.get_logs().lines)

        stopped = await svc.stop_run()
        assert stopped is not None
        assert stopped.status == "stopped"
        assert svc.is_running is False
    finally:
        db.close()


@pytest.mark.asyncio
async def test_scheduler_registers_and_deduplicates_daily_script_run(tmp_path: Path, make_settings):
    data_dir = tmp_path / "data"
    fake_root = tmp_path / "repo"
    (fake_root / "dist").mkdir(parents=True)
    (fake_root / "config.example.json").write_text('{"headless": false, "sessionPath": "sessions"}')
    (fake_root / "dist" / "index.js").write_text("console.log('DAILY_OK');\n")

    settings = make_settings(
        scheduler_enabled=True,
        script_data_dir=str(data_dir),
        script_schedule_enabled=True,
        script_run_time="09:15",
    )
    db = Database(settings.database_path)
    db.initialize()
    client = make_mock_client(lambda req: httpx.Response(204))
    notifier = DiscordNotifier(settings, client=client)
    activity_svc = ActivityService(db, settings)
    script_svc = ScriptService(settings, db, project_root=fake_root)
    scheduler = ReminderScheduler(
        settings, db, activity_svc, notifier, script_service=script_svc
    )

    try:
        scheduler.start()
        assert scheduler.get_next_run_iso("daily_script_run") is not None

        first = await scheduler.run_scheduled_script()
        assert first["status"] == "succeeded"

        second = await scheduler.run_scheduled_script()
        assert second["status"] == "skipped_duplicate"
    finally:
        scheduler.shutdown()
        await notifier.close()
        db.close()
