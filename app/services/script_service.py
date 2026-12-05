"""Headless Node.js Microsoft-Rewards-Script runner and Railway volume bridge."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from app.config import Settings
from app.database import Database, utc_now_iso
from app.logging_config import redact_secrets
from app.models import ScriptLogsResponse, ScriptRunRecord, ScriptStatusResponse

logger = logging.getLogger(__name__)

_ACCOUNT_EMAIL_RE = re.compile(r"^ACCOUNT_([1-9]\d*)_EMAIL$")
_SENSITIVE_ENV_MARKERS = ("PASSWORD", "TOTP_SECRET", "BOTTOKEN", "API_TOKEN", "DISCORD_URL", "NTFY_TOKEN")
_SQLITE_HEADER = b"SQLite format 3\x00"
_MAX_SESSION_DB_BYTES = 50 * 1024 * 1024


class ScriptDisabledError(RuntimeError):
    """Raised when script runner integration is disabled."""


class ScriptUnavailableError(RuntimeError):
    """Raised when Node.js or built script artifacts are missing."""


class ScriptAlreadyRunningError(RuntimeError):
    """Raised when attempting to start a run while one is already active."""


class InvalidSessionDatabaseError(ValueError):
    """Raised when an uploaded sessions.db payload is invalid."""


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=4)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


class ScriptService:
    """Manages headless Microsoft-Rewards-Script configuration, execution, and sessions."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        project_root: Path | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.project_root = (project_root or Path(__file__).resolve().parents[2]).resolve()
        self._run_lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._runner_task: asyncio.Task[ScriptRunRecord] | None = None
        self._current_run: ScriptRunRecord | None = None
        self._last_run: ScriptRunRecord | None = None
        self._log_buffer: deque[str] = deque(maxlen=500)
        self._node_version_cache: str | None = None
        self._stop_requested = False

    @property
    def data_dir(self) -> Path:
        if self.settings.script_data_dir:
            return Path(self.settings.script_data_dir).resolve()
        if self.settings.database_path != ":memory:":
            db_parent = Path(self.settings.database_path).parent
            if db_parent.as_posix() == "/data":
                return Path("/data")
        return self.project_root

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.json"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "sessions"

    @property
    def diagnostics_dir(self) -> Path:
        return self.data_dir / "diagnostics"

    @property
    def is_running(self) -> bool:
        return self._current_run is not None

    def _collect_secrets(self) -> list[str]:
        secrets = list(self.settings.secret_strings())
        for key, value in os.environ.items():
            if not value or not value.strip():
                continue
            upper = key.upper()
            if any(marker in upper for marker in _SENSITIVE_ENV_MARKERS):
                secrets.append(value.strip())
        return secrets

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._collect_secrets())

    def _node_executable(self) -> str | None:
        return shutil.which("node")

    def _get_node_version(self) -> str | None:
        if self._node_version_cache is not None:
            return self._node_version_cache
        node_bin = self._node_executable()
        if not node_bin:
            return None
        try:
            proc = subprocess.run(
                [node_bin, "-v"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                self._node_version_cache = proc.stdout.strip()
                return self._node_version_cache
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    def _entry_path(self, mode: Literal["run", "regenerate_sessions"]) -> Path:
        if mode == "regenerate_sessions":
            return self.project_root / "dist" / "session" / "RegenerateSessions.js"
        return self.project_root / "dist" / "index.js"

    def _has_chromium_browser(self) -> bool:
        candidates: list[Path] = [
            self.project_root / "node_modules" / "patchright-core" / ".local-browsers",
        ]
        env_browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
        if env_browsers and env_browsers != "0":
            candidates.append(Path(env_browsers))
        if os.name == "nt":
            local_app_data = os.environ.get("LOCALAPPDATA")
            if local_app_data:
                candidates.append(Path(local_app_data) / "ms-playwright")
        else:
            candidates.append(Path.home() / ".cache" / "ms-playwright")

        for base in candidates:
            if not base.is_dir():
                continue
            try:
                for entry in base.iterdir():
                    if entry.is_dir() and "chromium" in entry.name.lower():
                        return True
            except OSError:
                continue
        return False

    def _count_configured_accounts(self) -> int:
        slots: set[str] = set()
        for key, value in os.environ.items():
            if not value or not value.strip():
                continue
            match = _ACCOUNT_EMAIL_RE.match(key)
            if match:
                slots.add(match.group(1))
        return len(slots)

    def ensure_runtime_files(self) -> Path:
        """Prepare persistent config.json, sessions/, and diagnostics/ directories."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.session_path.mkdir(parents=True, exist_ok=True)
        self.diagnostics_dir.mkdir(parents=True, exist_ok=True)

        target_config = self.config_path
        if not target_config.exists():
            seed_source = self.project_root / "config.json"
            if not seed_source.exists():
                seed_source = self.project_root / "config.example.json"
            if not seed_source.exists():
                raise ScriptUnavailableError(
                    "Neither config.json nor config.example.json exists in project root"
                )
            data = json.loads(seed_source.read_text(encoding="utf-8"))
        else:
            data = json.loads(target_config.read_text(encoding="utf-8"))

        if not isinstance(data, dict):
            raise ScriptUnavailableError("config.json must contain a JSON object")

        changed = not target_config.exists()
        desired_session = str(self.session_path)
        if self.data_dir != self.project_root and data.get("sessionPath") in (None, "", "sessions"):
            data["sessionPath"] = desired_session
            changed = True
        elif not data.get("sessionPath"):
            data["sessionPath"] = desired_session
            changed = True

        if self.settings.script_headless and data.get("headless") is not True:
            data["headless"] = True
            changed = True

        if changed:
            _atomic_write_json(target_config, data)

        return target_config

    def build_subprocess_env(self) -> dict[str, str]:
        """Construct environment variables for headless Railway / local execution."""
        env = os.environ.copy()
        env["SCRIPT_CONFIG_PATH"] = str(self.config_path)
        env["SCRIPT_DATA_DIR"] = str(self.data_dir)
        env["TZ"] = self.settings.reminder_timezone
        env["API_DIAGNOSTICS_DIR"] = str(self.diagnostics_dir)

        local_browsers = (
            self.project_root / "node_modules" / "patchright-core" / ".local-browsers"
        )
        if local_browsers.is_dir() and "PLAYWRIGHT_BROWSERS_PATH" not in env:
            env["PLAYWRIGHT_BROWSERS_PATH"] = "0"

        if self.settings.script_headless:
            env["FORCE_HEADLESS"] = "1"

        if (
            self.settings.script_sync_discord_webhook
            and "CONFIG_DISCORD_ENABLED" not in env
            and "CONFIG_DISCORD_URL" not in env
        ):
            env["CONFIG_DISCORD_ENABLED"] = "true"
            env["CONFIG_DISCORD_URL"] = self.settings.discord_webhook_url.get_secret_value()

        existing_opts = env.get("NODE_OPTIONS", "")
        if "--disable-warning=ExperimentalWarning" not in existing_opts:
            env["NODE_OPTIONS"] = (
                f"{existing_opts} --disable-warning=ExperimentalWarning".strip()
            )
        return env

    def get_status(self) -> ScriptStatusResponse:
        """Inspect Node.js, Chromium, config, session DB, and run state."""
        node_version = self._get_node_version()
        node_ok = node_version is not None
        dist_ok = self._entry_path("run").is_file()
        chromium_ok = self._has_chromium_browser()
        config_exists = self.config_path.is_file()
        session_db_exists = (self.session_path / "sessions.db").is_file()
        accounts_count = self._count_configured_accounts()

        issues: list[str] = []
        if not self.settings.script_enabled:
            issues.append("SCRIPT_ENABLED is false")
        if not node_ok:
            issues.append("Node.js binary not found in PATH")
        if not dist_ok:
            issues.append("dist/index.js not built (run `npm run build`)")
        if not chromium_ok:
            issues.append("Patchright Chromium browser not installed (run `npm run install:browser`)")
        if accounts_count == 0:
            issues.append("No ACCOUNT_N_EMAIL environment variables configured")

        ready = (
            self.settings.script_enabled
            and node_ok
            and dist_ok
            and chromium_ok
            and accounts_count > 0
        )

        return ScriptStatusResponse(
            enabled=self.settings.script_enabled,
            ready=ready,
            node_available=node_ok,
            node_version=node_version,
            dist_built=dist_ok,
            chromium_available=chromium_ok,
            headless_forced=self.settings.script_headless or _is_truthy(os.environ.get("FORCE_HEADLESS")),
            config_path=str(self.config_path),
            config_exists=config_exists,
            session_path=str(self.session_path),
            session_db_exists=session_db_exists,
            accounts_configured=accounts_count,
            running=self.is_running,
            current_run=self._current_run,
            last_run=self._last_run,
            issues=issues,
        )

    def get_logs(self, tail: int = 100) -> ScriptLogsResponse:
        bounded = max(1, min(tail, 500))
        lines = list(self._log_buffer)[-bounded:]
        active_id = (
            self._current_run.run_id
            if self._current_run
            else (self._last_run.run_id if self._last_run else None)
        )
        return ScriptLogsResponse(
            running=self.is_running,
            run_id=active_id,
            lines=lines,
            total_buffered=len(self._log_buffer),
        )

    async def start_run(
        self,
        *,
        mode: Literal["run", "regenerate_sessions"] = "run",
        args: list[str] | None = None,
    ) -> ScriptRunRecord:
        """Start a headless script execution in the background."""
        if not self.settings.script_enabled:
            raise ScriptDisabledError("Script runner is disabled (SCRIPT_ENABLED=false)")

        node_bin = self._node_executable()
        if not node_bin:
            raise ScriptUnavailableError("Node.js binary not found in PATH")

        entry = self._entry_path(mode)
        if not entry.is_file():
            raise ScriptUnavailableError(f"Script entrypoint missing: {entry}")

        async with self._run_lock:
            if self._current_run is not None:
                raise ScriptAlreadyRunningError(
                    f"Script run {self._current_run.run_id} is already in progress"
                )

            self.ensure_runtime_files()
            run_id = uuid.uuid4().hex[:12]
            started_at = utc_now_iso()
            record = ScriptRunRecord(
                run_id=run_id,
                mode=mode,
                status="running",
                started_at=started_at,
            )
            self._current_run = record
            self._stop_requested = False
            self._log_buffer.clear()

            cmd = [node_bin, str(entry), *(args or [])]
            env = self.build_subprocess_env()
            self._runner_task = asyncio.create_task(
                self._execute_subprocess(record, cmd, env),
                name=f"script-{mode}-{run_id}",
            )
            return record

    async def run_once(
        self,
        *,
        mode: Literal["run", "regenerate_sessions"] = "run",
        args: list[str] | None = None,
    ) -> ScriptRunRecord:
        """Start a script execution and await completion."""
        await self.start_run(mode=mode, args=args)
        assert self._runner_task is not None
        return await self._runner_task

    async def _stream_pipe(self, stream: asyncio.StreamReader | None, prefix: str) -> None:
        if stream is None:
            return
        while True:
            raw = await stream.readline()
            if not raw:
                break
            line = self._redact(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
            if not line:
                continue
            self._log_buffer.append(f"[{prefix}] {line}")
            logger.info("script %s: %s", prefix, line)

    async def _execute_subprocess(
        self,
        record: ScriptRunRecord,
        cmd: list[str],
        env: dict[str, str],
    ) -> ScriptRunRecord:
        started_monotonic = asyncio.get_running_loop().time()
        status_final: Literal["succeeded", "failed", "stopped", "timed_out"] = "failed"
        exit_code: int | None = None
        err_msg: str | None = None

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.project_root),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._process = proc
            readers = asyncio.gather(
                self._stream_pipe(proc.stdout, "stdout"),
                self._stream_pipe(proc.stderr, "stderr"),
            )
            try:
                exit_code = await asyncio.wait_for(
                    proc.wait(),
                    timeout=float(self.settings.script_timeout_seconds),
                )
                await readers
                if self._stop_requested:
                    status_final = "stopped"
                elif exit_code == 0:
                    status_final = "succeeded"
                else:
                    status_final = "failed"
                    err_msg = f"Script exited with code {exit_code}"
            except asyncio.TimeoutError:
                status_final = "timed_out"
                err_msg = f"Script exceeded timeout ({self.settings.script_timeout_seconds}s)"
                await self._terminate_process(proc, force=False)
                await readers
                exit_code = proc.returncode
            except asyncio.CancelledError:
                status_final = "stopped"
                readers.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers
                await self._terminate_process(proc, force=False)
                raise
        except Exception as exc:
            err_msg = self._redact(f"{type(exc).__name__}: {exc}")
            logger.exception("Script subprocess execution failed", extra={"error": err_msg})
        finally:
            finished_at = utc_now_iso()
            duration = round(asyncio.get_running_loop().time() - started_monotonic, 3)
            completed = ScriptRunRecord(
                run_id=record.run_id,
                mode=record.mode,
                status=status_final,
                started_at=record.started_at,
                finished_at=finished_at,
                exit_code=exit_code,
                duration_seconds=duration,
                error=err_msg,
            )
            self._process = None
            self._current_run = None
            self._last_run = completed
            self._runner_task = None
            with contextlib.suppress(Exception):
                self.db.update_scheduler_state(
                    f"script_{record.mode}",
                    last_run_at=finished_at,
                    last_status=status_final,
                    last_error=err_msg,
                )

        return completed

    async def _terminate_process(
        self, proc: asyncio.subprocess.Process, *, force: bool
    ) -> None:
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            if force:
                proc.kill()
            else:
                proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=5.0)

    async def stop_run(self, *, force: bool = False) -> ScriptRunRecord | None:
        """Stop an active script subprocess gracefully (or forcefully)."""
        proc = self._process
        task = self._runner_task
        current = self._current_run
        if current is None or proc is None:
            return None
        self._stop_requested = True
        await self._terminate_process(proc, force=force)
        if task is not None:
            with contextlib.suppress(Exception):
                return await task
        return self._last_run

    def import_sessions_db(self, payload: bytes) -> dict[str, Any]:
        """Validate and atomically install an uploaded sessions.db file."""
        if self.is_running:
            raise ScriptAlreadyRunningError(
                "Stop the active script run before importing sessions.db"
            )
        if not payload:
            raise InvalidSessionDatabaseError("Uploaded sessions.db is empty")
        if len(payload) > _MAX_SESSION_DB_BYTES:
            raise InvalidSessionDatabaseError("Uploaded sessions.db exceeds 50 MB limit")
        if not payload.startswith(_SQLITE_HEADER):
            raise InvalidSessionDatabaseError("Uploaded file is not a valid SQLite 3 database")

        self.session_path.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="sessions-import-", suffix=".db", dir=str(self.session_path))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)

            conn = sqlite3.connect(tmp_name, timeout=5.0)
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()
                if not integrity or integrity[0] != "ok":
                    raise InvalidSessionDatabaseError(
                        f"Uploaded SQLite database failed integrity check: {integrity}"
                    )
                row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'"
                ).fetchone()
                if row is None:
                    raise InvalidSessionDatabaseError(
                        "Uploaded SQLite database is missing the required 'sessions' table"
                    )
                count_row = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()
                session_count = int(count_row[0]) if count_row else 0
            finally:
                conn.close()

            target_db = self.session_path / "sessions.db"
            # Remove stale WAL/SHM/journal sidecar files before replacing sessions.db
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(f"{target_db}{suffix}")
                if sidecar.exists():
                    sidecar.unlink()

            os.replace(tmp_name, target_db)
            return {
                "imported": True,
                "session_path": str(target_db),
                "sessions_count": session_count,
                "imported_at": datetime.now(timezone.utc).isoformat(),
            }
        except sqlite3.DatabaseError as exc:
            raise InvalidSessionDatabaseError(f"Corrupt SQLite database: {exc}") from exc
        finally:
            if os.path.exists(tmp_name):
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
