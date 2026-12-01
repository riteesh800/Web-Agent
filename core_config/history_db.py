import contextlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import List, Dict, Any, Optional

from core_config.environment_loader import is_serverless_environment
from core_config.supabase_store import SupabaseStore

_history_logger = logging.getLogger("web_agent.history_db")


class TaskHistoryDatabase:
    storage_root = Path(__file__).resolve().parent.parent
    _DEFAULT_DB_PATH = storage_root / "task_history.db"
    DB_PATH = _DEFAULT_DB_PATH
    _db_lock = threading.RLock()

    @classmethod
    def _use_supabase(cls) -> bool:
        return cls.DB_PATH == cls._DEFAULT_DB_PATH and SupabaseStore.is_configured()

    @classmethod
    def _effective_sqlite_path(cls) -> Path:
        if cls.DB_PATH == cls._DEFAULT_DB_PATH and is_serverless_environment():
            return Path(tempfile.gettempdir()) / "task_history.db"
        return cls.DB_PATH

    @classmethod
    def _get_connection(cls) -> sqlite3.Connection:
        db_path = cls._effective_sqlite_path()
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), timeout=5.0)
        except OSError:
            fallback_path = Path(tempfile.gettempdir()) / db_path.name
            fallback_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(fallback_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @classmethod
    def initialize(cls):
        with cls._db_lock:
            with contextlib.closing(cls._get_connection()) as conn:
                with conn:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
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
        if cls._use_supabase():
            try:
                SupabaseStore.save_handoff_snapshot(
                    run_key=run_key,
                    task_text=task_text,
                    active_provider=active_provider,
                    active_model=active_model,
                    steps=steps,
                    switches=switches,
                )
                return
            except Exception as exc:
                _history_logger.warning(f"Supabase save_handoff_snapshot fallback to SQLite: {exc}")
        with cls._db_lock:
            cls.initialize()
            with contextlib.closing(cls._get_connection()) as conn:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO handoff_history (run_key, task, active_provider, active_model, steps_json, switches_json, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, STRFTIME('%Y-%m-%d %H:%M:%f', 'now'))
                        ON CONFLICT(run_key) DO UPDATE SET
                            task = excluded.task,
                            active_provider = excluded.active_provider,
                            active_model = excluded.active_model,
                            steps_json = excluded.steps_json,
                            switches_json = excluded.switches_json,
                            updated_at = STRFTIME('%Y-%m-%d %H:%M:%f', 'now')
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
                            SELECT run_key FROM handoff_history ORDER BY updated_at DESC, rowid DESC LIMIT 10
                        )
                    """)

    @classmethod
    def get_handoff_snapshot(cls, run_key: str) -> Optional[Dict[str, Any]]:
        """Load a persisted handoff history snapshot by run_key."""
        if not run_key:
            return None
        if cls._use_supabase():
            try:
                return SupabaseStore.get_handoff_snapshot(run_key)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_handoff_snapshot fallback to SQLite: {exc}")
        with cls._db_lock:
            cls.initialize()
            with contextlib.closing(cls._get_connection()) as conn:
                row = conn.execute(
                    "SELECT run_key, task, active_provider, active_model, steps_json, switches_json, updated_at "
                    "FROM handoff_history WHERE run_key = ?",
                    (run_key,),
                ).fetchone()
                if not row:
                    return None
                try:
                    steps = json.loads(row["steps_json"])
                except (TypeError, ValueError):
                    steps = []
                try:
                    switches = json.loads(row["switches_json"])
                except (TypeError, ValueError):
                    switches = []
                return {
                    "run_key": row["run_key"],
                    "task": row["task"],
                    "active_provider": row["active_provider"],
                    "active_model": row["active_model"],
                    "steps": steps if isinstance(steps, list) else [],
                    "switches": switches if isinstance(switches, list) else [],
                    "updated_at": row["updated_at"],
                }

    @classmethod
    def record_task(cls, task_text: str, succeeded: bool):
        cleaned_task = (task_text or "").strip()
        if not cleaned_task:
            return
        if cls._use_supabase():
            try:
                SupabaseStore.record_task(cleaned_task, succeeded)
                return
            except Exception as exc:
                _history_logger.warning(f"Supabase record_task fallback to SQLite: {exc}")
        with cls._db_lock:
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
        safe_limit = max(1, int(limit))
        if cls._use_supabase():
            try:
                return SupabaseStore.get_recent_tasks(limit=safe_limit)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_recent_tasks fallback to SQLite: {exc}")
        with cls._db_lock:
            cls.initialize()
            with contextlib.closing(cls._get_connection()) as conn:
                cursor = conn.execute(
                    "SELECT id, task, succeeded, created_at FROM task_history ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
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
        if cls._use_supabase():
            try:
                SupabaseStore.clear_tasks()
                return
            except Exception as exc:
                _history_logger.warning(f"Supabase clear_all fallback to SQLite: {exc}")
        with cls._db_lock:
            cls.initialize()
            with contextlib.closing(cls._get_connection()) as conn:
                with conn:
                    conn.execute("DELETE FROM task_history")
