"""SQLite persistence layer for activity tracking, notes, and idempotent scheduling."""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS activities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    activity_date TEXT NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('daily_set', 'quiz', 'other')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'completed', 'skipped')),
    points_estimate INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_activities_date
    ON activities (activity_date, category, status);

CREATE TABLE IF NOT EXISTS daily_notes (
    log_date TEXT PRIMARY KEY,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_date TEXT NOT NULL,
    notification_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    UNIQUE (reminder_date, notification_type)
);

CREATE INDEX IF NOT EXISTS idx_deliveries_date_type
    ON notification_deliveries (reminder_date, notification_type);

CREATE TABLE IF NOT EXISTS scheduler_state (
    job_name TEXT PRIMARY KEY,
    last_run_at TEXT,
    last_status TEXT,
    next_run_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thread-safe SQLite database wrapper with WAL mode and schema initialization."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def initialize(self) -> None:
        """Ensure parent directory exists, open connection, and apply schema."""
        with self._lock:
            if self.db_path != ":memory:":
                parent = Path(self.db_path).parent
                parent.mkdir(parents=True, exist_ok=True)
            if self._conn is None:
                self._conn = sqlite3.connect(
                    self.db_path,
                    check_same_thread=False,
                    timeout=10.0,
                )
                self._conn.row_factory = sqlite3.Row
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA foreign_keys=ON;")
                self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()
            logger.info("SQLite database initialized", extra={"db_path": self.db_path})

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                logger.info("SQLite database connection closed")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a locked SQLite connection inside a transaction."""
        with self._lock:
            if self._conn is None:
                self.initialize()
            assert self._conn is not None
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def ping(self) -> bool:
        """Verify database responsiveness."""
        try:
            with self.transaction() as conn:
                row = conn.execute("SELECT 1 AS ok").fetchone()
                return bool(row and row["ok"] == 1)
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------------
    # Activities CRUD
    # ------------------------------------------------------------------
    def create_activity(
        self,
        *,
        activity_date: str,
        title: str,
        category: str,
        status: str = "pending",
        points_estimate: int = 0,
        notes: str | None = None,
    ) -> sqlite3.Row:
        now = utc_now_iso()
        completed_at = now if status == "completed" else None
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO activities (
                    activity_date, title, category, status, points_estimate,
                    notes, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    activity_date,
                    title,
                    category,
                    status,
                    points_estimate,
                    notes,
                    now,
                    now,
                    completed_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM activities WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            assert row is not None
            return row

    def get_activity(self, activity_id: int) -> sqlite3.Row | None:
        with self.transaction() as conn:
            return conn.execute(
                "SELECT * FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()

    def list_activities_by_date(self, activity_date: str) -> list[sqlite3.Row]:
        with self.transaction() as conn:
            return conn.execute(
                """
                SELECT * FROM activities
                WHERE activity_date = ?
                ORDER BY
                    CASE category
                        WHEN 'daily_set' THEN 1
                        WHEN 'quiz' THEN 2
                        ELSE 3
                    END,
                    id ASC
                """,
                (activity_date,),
            ).fetchall()

    def list_activities_range(self, start_date: str, end_date: str) -> list[sqlite3.Row]:
        with self.transaction() as conn:
            return conn.execute(
                """
                SELECT * FROM activities
                WHERE activity_date BETWEEN ? AND ?
                ORDER BY activity_date DESC, id ASC
                """,
                (start_date, end_date),
            ).fetchall()

    def list_distinct_activity_dates(self, limit: int = 14) -> list[str]:
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT activity_date FROM (
                    SELECT activity_date FROM activities
                    UNION
                    SELECT log_date AS activity_date FROM daily_notes
                )
                ORDER BY activity_date DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [str(r["activity_date"]) for r in rows]

    def update_activity(
        self,
        activity_id: int,
        *,
        title: str | None = None,
        category: str | None = None,
        status: str | None = None,
        points_estimate: int | None = None,
        notes: str | None = None,
    ) -> sqlite3.Row | None:
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()
            if existing is None:
                return None

            now = utc_now_iso()
            new_title = title if title is not None else existing["title"]
            new_category = category if category is not None else existing["category"]
            new_status = status if status is not None else existing["status"]
            new_points = (
                points_estimate if points_estimate is not None else existing["points_estimate"]
            )
            new_notes = notes if notes is not None else existing["notes"]

            if new_status == "completed":
                completed_at = existing["completed_at"] or now
            else:
                completed_at = None

            conn.execute(
                """
                UPDATE activities
                SET title = ?, category = ?, status = ?, points_estimate = ?,
                    notes = ?, updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_category,
                    new_status,
                    new_points,
                    new_notes,
                    now,
                    completed_at,
                    activity_id,
                ),
            )
            return conn.execute(
                "SELECT * FROM activities WHERE id = ?", (activity_id,)
            ).fetchone()

    def delete_activity(self, activity_id: int) -> bool:
        with self.transaction() as conn:
            cursor = conn.execute("DELETE FROM activities WHERE id = ?", (activity_id,))
            return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Daily Notes
    # ------------------------------------------------------------------
    def upsert_daily_note(self, log_date: str, note: str) -> sqlite3.Row:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO daily_notes (log_date, note, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(log_date) DO UPDATE SET
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (log_date, note, now),
            )
            row = conn.execute(
                "SELECT * FROM daily_notes WHERE log_date = ?", (log_date,)
            ).fetchone()
            assert row is not None
            return row

    def get_daily_note(self, log_date: str) -> sqlite3.Row | None:
        with self.transaction() as conn:
            return conn.execute(
                "SELECT * FROM daily_notes WHERE log_date = ?", (log_date,)
            ).fetchone()

    # ------------------------------------------------------------------
    # Notification Idempotency & Audit Trail
    # ------------------------------------------------------------------
    def claim_notification_slot(
        self,
        reminder_date: str,
        notification_type: str,
        *,
        allow_retry_if_failed: bool = True,
    ) -> bool:
        """Atomically claim a notification slot for (date, type).

        Returns True if caller should proceed to send, False if already sent or in-flight.
        """
        now = utc_now_iso()
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO notification_deliveries (
                    reminder_date, notification_type, status, attempts, created_at
                ) VALUES (?, ?, 'pending', 0, ?)
                """,
                (reminder_date, notification_type, now),
            )
            if cursor.rowcount == 1:
                return True

            if allow_retry_if_failed:
                retry_cursor = conn.execute(
                    """
                    UPDATE notification_deliveries
                    SET status = 'pending', error_message = NULL
                    WHERE reminder_date = ? AND notification_type = ? AND status = 'failed'
                    """,
                    (reminder_date, notification_type),
                )
                return retry_cursor.rowcount == 1

            return False

    def record_notification_result(
        self,
        reminder_date: str,
        notification_type: str,
        *,
        success: bool,
        attempts: int,
        error_message: str | None = None,
    ) -> None:
        now = utc_now_iso()
        status = "sent" if success else "failed"
        delivered_at = now if success else None
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO notification_deliveries (
                    reminder_date, notification_type, status, attempts,
                    error_message, created_at, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(reminder_date, notification_type) DO UPDATE SET
                    status = excluded.status,
                    attempts = notification_deliveries.attempts + excluded.attempts,
                    error_message = excluded.error_message,
                    delivered_at = COALESCE(excluded.delivered_at, notification_deliveries.delivered_at)
                """,
                (
                    reminder_date,
                    notification_type,
                    status,
                    attempts,
                    error_message,
                    now,
                    delivered_at,
                ),
            )

    def get_notification_record(
        self, reminder_date: str, notification_type: str
    ) -> sqlite3.Row | None:
        with self.transaction() as conn:
            return conn.execute(
                """
                SELECT * FROM notification_deliveries
                WHERE reminder_date = ? AND notification_type = ?
                """,
                (reminder_date, notification_type),
            ).fetchone()

    # ------------------------------------------------------------------
    # Scheduler State
    # ------------------------------------------------------------------
    def update_scheduler_state(
        self,
        job_name: str,
        *,
        last_run_at: str | None = None,
        last_status: str | None = None,
        next_run_at: str | None = None,
        last_error: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO scheduler_state (
                    job_name, last_run_at, last_status, next_run_at, last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_name) DO UPDATE SET
                    last_run_at = COALESCE(excluded.last_run_at, scheduler_state.last_run_at),
                    last_status = COALESCE(excluded.last_status, scheduler_state.last_status),
                    next_run_at = COALESCE(excluded.next_run_at, scheduler_state.next_run_at),
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (job_name, last_run_at, last_status, next_run_at, last_error, now),
            )

    def get_scheduler_state(self, job_name: str) -> sqlite3.Row | None:
        with self.transaction() as conn:
            return conn.execute(
                "SELECT * FROM scheduler_state WHERE job_name = ?", (job_name,)
            ).fetchone()
