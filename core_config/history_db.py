import contextlib
import json
import sqlite3
from pathlib import Path
from typing import List, Dict, Any, Optional


class TaskHistoryDatabase:
    storage_root = Path(__file__).resolve().parent.parent
    DB_PATH = storage_root / "task_history.db"

    @classmethod
    def _get_connection(cls) -> sqlite3.Connection:
        cls.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(cls.DB_PATH), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @classmethod
    def initialize(cls):
        with contextlib.closing(cls._get_connection()) as conn:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS task_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task TEXT NOT NULL,
                        succeeded BOOLEAN NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS handoff_history (
                        run_key TEXT PRIMARY KEY,
                        task TEXT NOT NULL,
                        active_provider TEXT NOT NULL,
                        active_model TEXT NOT NULL,
                        steps_json TEXT NOT NULL,
                        switches_json TEXT NOT NULL,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

    @classmethod
    def save_handoff_snapshot(
        cls,
        run_key: str,
        task_text: str,
        active_provider: str,
        active_model: str,
        steps: List[Dict[str, Any]],
        switches: List[Dict[str, Any]],
    ):
        """Persist execution progress and model switch history so later models understand prior steps."""
        if not run_key:
            return
        cls.initialize()
        with contextlib.closing(cls._get_connection()) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO handoff_history (run_key, task, active_provider, active_model, steps_json, switches_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(run_key) DO UPDATE SET
                        task = excluded.task,
                        active_provider = excluded.active_provider,
                        active_model = excluded.active_model,
                        steps_json = excluded.steps_json,
                        switches_json = excluded.switches_json,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        run_key,
                        (task_text or "").strip(),
                        active_provider,
                        active_model,
                        json.dumps(steps, ensure_ascii=False, default=str),
                        json.dumps(switches, ensure_ascii=False, default=str),
                    ),
                )
                conn.execute("""
                    DELETE FROM handoff_history
                    WHERE run_key NOT IN (
                        SELECT run_key FROM handoff_history ORDER BY updated_at DESC LIMIT 10
                    )
                """)

    @classmethod
    def get_handoff_snapshot(cls, run_key: str) -> Optional[Dict[str, Any]]:
        """Load a persisted handoff history snapshot by run_key."""
        if not run_key:
            return None
        cls.initialize()
        with contextlib.closing(cls._get_connection()) as conn:
            row = conn.execute(
                "SELECT run_key, task, active_provider, active_model, steps_json, switches_json, updated_at "
                "FROM handoff_history WHERE run_key = ?",
                (run_key,),
            ).fetchone()
            if not row:
                return None
            return {
                "run_key": row["run_key"],
                "task": row["task"],
                "active_provider": row["active_provider"],
                "active_model": row["active_model"],
                "steps": json.loads(row["steps_json"]),
                "switches": json.loads(row["switches_json"]),
                "updated_at": row["updated_at"],
            }

    @classmethod
    def record_task(cls, task_text: str, succeeded: bool):
        cleaned_task = (task_text or "").strip()
        if not cleaned_task:
            return
        cls.initialize()
        with contextlib.closing(cls._get_connection()) as conn:
            with conn:
                conn.execute(
                    "INSERT INTO task_history (task, succeeded) VALUES (?, ?)",
                    (cleaned_task, 1 if succeeded else 0),
                )
                # Permanently forget any records beyond the latest 10
                conn.execute("""
                    DELETE FROM task_history 
                    WHERE id NOT IN (
                        SELECT id FROM task_history ORDER BY id DESC LIMIT 10
                    )
                """)

    @classmethod
    def get_recent_tasks(cls, limit: int = 10) -> List[Dict[str, Any]]:
        cls.initialize()
        with contextlib.closing(cls._get_connection()) as conn:
            cursor = conn.execute(
                "SELECT id, task, succeeded, created_at FROM task_history ORDER BY id DESC LIMIT ?",
                (limit,),
            )
            rows = cursor.fetchall()
            return [
                {
                    "id": row["id"],
                    "task": row["task"],
                    "succeeded": bool(row["succeeded"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    @classmethod
    def clear_all(cls):
        cls.initialize()
        with contextlib.closing(cls._get_connection()) as conn:
            with conn:
                conn.execute("DELETE FROM task_history")
