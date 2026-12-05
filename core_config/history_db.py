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
        return cls.DB_PATH == cls._DEFAULT_DB_PATH and SupabaseStore.is_available()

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
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                with conn:
                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS task_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id TEXT,
                            task TEXT NOT NULL,
                            succeeded BOOLEAN NOT NULL,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    cols = {row[1] for row in conn.execute("PRAGMA table_info(task_history)").fetchall()}
                    if "user_id" not in cols:
                        conn.execute("ALTER TABLE task_history ADD COLUMN user_id TEXT")
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_history_user ON task_history (user_id, id DESC)")

                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS chat_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id TEXT NOT NULL,
                            role TEXT NOT NULL,
                            message TEXT NOT NULL,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_history_user ON chat_history (user_id, id DESC)")

                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS users (
                            id TEXT PRIMARY KEY,
                            email TEXT NOT NULL UNIQUE,
                            name TEXT NOT NULL,
                            password_hash TEXT,
                            google_sub TEXT UNIQUE,
                            auth_provider TEXT NOT NULL DEFAULT 'password',
                            email_verified BOOLEAN NOT NULL DEFAULT 0,
                            avatar_url TEXT,
                            failed_login_count INTEGER NOT NULL DEFAULT 0,
                            locked_until TEXT,
                            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                            last_login_at TEXT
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

                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS user_api_keys (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id TEXT NOT NULL,
                            provider TEXT NOT NULL,
                            key_hash TEXT NOT NULL,
                            encrypted_key TEXT NOT NULL,
                            masked_key TEXT NOT NULL,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE (user_id, provider, key_hash)
                        )
                    """)
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_api_keys_user ON user_api_keys (user_id, provider, id)")

                    conn.execute("""
                        CREATE TABLE IF NOT EXISTS user_api_settings (
                            user_id TEXT PRIMARY KEY,
                            use_own_api BOOLEAN NOT NULL DEFAULT 0,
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
    def record_task(cls, task_text: str, succeeded: bool, user_id: Optional[str] = None):
        cleaned_task = (task_text or "").strip()
        if not cleaned_task:
            return
        if cls._use_supabase():
            try:
                SupabaseStore.record_task(cleaned_task, succeeded, user_id=user_id)
                return
            except Exception as exc:
                _history_logger.warning(f"Supabase record_task fallback to SQLite: {exc}")
        with cls._db_lock:
            cls.initialize()
            with contextlib.closing(cls._get_connection()) as conn:
                with conn:
                    conn.execute(
                        "INSERT INTO task_history (user_id, task, succeeded) VALUES (?, ?, ?)",
                        (user_id, cleaned_task, 1 if succeeded else 0),
                    )
                    # Permanently forget any records beyond the latest 10 for this scope
                    if user_id:
                        conn.execute(
                            """
                            DELETE FROM task_history
                            WHERE user_id = ?
                              AND id NOT IN (
                                  SELECT id FROM task_history WHERE user_id = ? ORDER BY id DESC LIMIT 10
                              )
                            """,
                            (user_id, user_id),
                        )
                    else:
                        conn.execute(
                            """
                            DELETE FROM task_history
                            WHERE user_id IS NULL
                              AND id NOT IN (
                                  SELECT id FROM task_history WHERE user_id IS NULL ORDER BY id DESC LIMIT 10
                              )
                            """
                        )

    @classmethod
    def get_recent_tasks(cls, limit: int = 10, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
        safe_limit = max(1, int(limit))
        if cls._use_supabase():
            try:
                return SupabaseStore.get_recent_tasks(limit=safe_limit, user_id=user_id)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_recent_tasks fallback to SQLite: {exc}")
        with cls._db_lock:
            cls.initialize()
            with contextlib.closing(cls._get_connection()) as conn:
                if user_id:
                    cursor = conn.execute(
                        "SELECT id, user_id, task, succeeded, created_at FROM task_history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                        (user_id, safe_limit),
                    )
                else:
                    cursor = conn.execute(
                        "SELECT id, user_id, task, succeeded, created_at FROM task_history WHERE user_id IS NULL ORDER BY id DESC LIMIT ?",
                        (safe_limit,),
                    )
                rows = cursor.fetchall()
                return [
                    {
                        "id": row["id"],
                        "user_id": row["user_id"],
                        "task": row["task"],
                        "succeeded": bool(row["succeeded"]),
                        "created_at": row["created_at"],
                    }
                    for row in rows
                ]

    @classmethod
    def clear_all(cls, user_id: Optional[str] = None):
        if cls._use_supabase():
            try:
                SupabaseStore.clear_tasks(user_id=user_id)
                return
            except Exception as exc:
                _history_logger.warning(f"Supabase clear_all fallback to SQLite: {exc}")
        with cls._db_lock:
            cls.initialize()
            with contextlib.closing(cls._get_connection()) as conn:
                with conn:
                    if user_id:
                        conn.execute("DELETE FROM task_history WHERE user_id = ?", (user_id,))
                    else:
                        conn.execute("DELETE FROM task_history")


class ChatHistoryDatabase:
    """Isolated per-user AI Chat history capped strictly at the latest 10 messages."""

    @classmethod
    def record_turn(cls, *, user_id: str, user_message: str, assistant_reply: str) -> None:
        cls.record_message(user_id=user_id, role="user", message=user_message)
        cls.record_message(user_id=user_id, role="assistant", message=assistant_reply)

    @classmethod
    def record_message(cls, *, user_id: str, role: str, message: str) -> None:
        clean_uid = (user_id or "").strip()
        clean_msg = (message or "").strip()
        clean_role = (role or "user").strip().lower()
        if not clean_uid or not clean_msg:
            return
        if TaskHistoryDatabase._use_supabase():
            try:
                SupabaseStore.record_chat_message(user_id=clean_uid, role=clean_role, message=clean_msg)
                return
            except Exception as exc:
                _history_logger.warning(f"Supabase record_chat_message fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                with conn:
                    conn.execute(
                        "INSERT INTO chat_history (user_id, role, message) VALUES (?, ?, ?)",
                        (clean_uid, clean_role, clean_msg),
                    )
                    conn.execute(
                        """
                        DELETE FROM chat_history
                        WHERE user_id = ?
                          AND id NOT IN (
                              SELECT id FROM chat_history WHERE user_id = ? ORDER BY id DESC LIMIT 10
                          )
                        """,
                        (clean_uid, clean_uid),
                    )

    @classmethod
    def get_recent_messages(cls, *, user_id: str, limit: int = 10) -> List[Dict[str, Any]]:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            return []
        safe_limit = max(1, min(10, int(limit)))
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.get_recent_chat_messages(user_id=clean_uid, limit=safe_limit)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_recent_chat_messages fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                rows = conn.execute(
                    "SELECT id, role, message, created_at FROM chat_history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (clean_uid, safe_limit),
                ).fetchall()
                return [
                    {
                        "id": row["id"],
                        "role": row["role"],
                        "text": row["message"],
                        "created_at": row["created_at"],
                    }
                    for row in reversed(rows)
                ]

    @classmethod
    def clear_user_history(cls, *, user_id: str) -> None:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            return
        if TaskHistoryDatabase._use_supabase():
            try:
                SupabaseStore.clear_chat_history(user_id=clean_uid)
                return
            except Exception as exc:
                _history_logger.warning(f"Supabase clear_chat_history fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                with conn:
                    conn.execute("DELETE FROM chat_history WHERE user_id = ?", (clean_uid,))


class UserDatabase:
    """User account persistence across Supabase (production) and SQLite (local/test)."""

    @staticmethod
    def _row_to_dict(row: Any) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        d = dict(row)
        d["email_verified"] = bool(d.get("email_verified"))
        d["failed_login_count"] = int(d.get("failed_login_count") or 0)
        return d

    @classmethod
    def create_user(cls, user_row: Dict[str, Any]) -> Dict[str, Any]:
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.create_user(user_row)
            except Exception as exc:
                _history_logger.warning(f"Supabase create_user fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO users (id, email, name, password_hash, google_sub, auth_provider, email_verified, avatar_url, failed_login_count, locked_until, created_at, last_login_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), ?)
                        """,
                        (
                            user_row["id"],
                            user_row["email"],
                            user_row["name"],
                            user_row.get("password_hash"),
                            user_row.get("google_sub"),
                            user_row.get("auth_provider", "password"),
                            1 if user_row.get("email_verified") else 0,
                            user_row.get("avatar_url"),
                            int(user_row.get("failed_login_count") or 0),
                            user_row.get("locked_until"),
                            user_row.get("created_at"),
                            user_row.get("last_login_at"),
                        ),
                    )
                row = conn.execute("SELECT * FROM users WHERE id = ?", (user_row["id"],)).fetchone()
                return cls._row_to_dict(row) or user_row

    @classmethod
    def get_by_email(cls, email: str) -> Optional[Dict[str, Any]]:
        clean = (email or "").strip().lower()
        if not clean:
            return None
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.get_user_by_email(clean)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_user_by_email fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                row = conn.execute("SELECT * FROM users WHERE email = ?", (clean,)).fetchone()
                return cls._row_to_dict(row)

    @classmethod
    def get_by_google_sub(cls, google_sub: str) -> Optional[Dict[str, Any]]:
        clean = (google_sub or "").strip()
        if not clean:
            return None
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.get_user_by_google_sub(clean)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_user_by_google_sub fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                row = conn.execute("SELECT * FROM users WHERE google_sub = ?", (clean,)).fetchone()
                return cls._row_to_dict(row)

    @classmethod
    def get_by_id(cls, user_id: str) -> Optional[Dict[str, Any]]:
        clean = (user_id or "").strip()
        if not clean:
            return None
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.get_user_by_id(clean)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_user_by_id fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                row = conn.execute("SELECT * FROM users WHERE id = ?", (clean,)).fetchone()
                return cls._row_to_dict(row)

    @classmethod
    def update_user(cls, user_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        clean_id = (user_id or "").strip()
        if not clean_id or not fields:
            return None
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.update_user(clean_id, fields)
            except Exception as exc:
                _history_logger.warning(f"Supabase update_user fallback to SQLite: {exc}")
        allowed_cols = {
            "name",
            "password_hash",
            "google_sub",
            "auth_provider",
            "email_verified",
            "avatar_url",
            "failed_login_count",
            "locked_until",
            "last_login_at",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed_cols}
        if not filtered:
            return cls.get_by_id(clean_id)
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            assignments = ", ".join(f"{col} = ?" for col in filtered.keys())
            values = [
                (1 if v else 0) if col == "email_verified" else v
                for col, v in filtered.items()
            ] + [clean_id]
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                with conn:
                    conn.execute(f"UPDATE users SET {assignments} WHERE id = ?", values)
                row = conn.execute("SELECT * FROM users WHERE id = ?", (clean_id,)).fetchone()
                return cls._row_to_dict(row)


class UserApiKeyDatabase:
    """Strictly user-isolated storage for personal API keys and 'Use My Own API' toggle."""

    REQUIRED_OWN_PROVIDERS = ("gemini", "groq", "openrouter")
    SUPPORTED_PROVIDERS = ("gemini", "groq", "openrouter", "openai", "anthropic")
    PROVIDER_LABELS = {
        "gemini": "Google Gemini",
        "groq": "Groq",
        "openrouter": "OpenRouter",
        "openai": "OpenAI",
        "anthropic": "Anthropic Claude",
    }
    MAX_KEYS_PER_PROVIDER = 5
    MAX_KEYS_PER_USER = 25

    @classmethod
    def normalize_provider(cls, raw_provider: str) -> str:
        cleaned = (raw_provider or "").strip().lower()
        if cleaned == "google":
            cleaned = "gemini"
        if cleaned == "claude":
            cleaned = "anthropic"
        if cleaned not in cls.SUPPORTED_PROVIDERS:
            raise ValueError(f"Unsupported provider '{raw_provider}'. Choose Gemini, Groq, OpenRouter, OpenAI, or Anthropic.")
        return cleaned

    @classmethod
    def validate_provider_and_key(cls, provider: str, raw_key: str) -> tuple[str, str]:
        prov = cls.normalize_provider(provider)
        key = (raw_key or "").strip()
        if not key:
            raise ValueError("API key cannot be blank.")
        if any(ch.isspace() or ord(ch) < 32 for ch in key):
            raise ValueError("API key cannot contain spaces or line breaks.")
        if len(key) < 8 or len(key) > 512:
            raise ValueError("Please enter a valid API key (8 to 512 characters).")

        # Catch common paste-under-wrong-provider mistakes early.
        if key.startswith("bu_"):
            raise ValueError("That is a Browser-Use Cloud key, not an AI model provider key.")
        if key.startswith("sk-or-v1-") and prov != "openrouter":
            raise ValueError("That looks like an OpenRouter key (sk-or-v1-...). Select OpenRouter as the provider.")
        if key.startswith("sk-ant-") and prov != "anthropic":
            raise ValueError("That looks like an Anthropic key (sk-ant-...). Select Anthropic as the provider.")
        if key.startswith("gsk_") and prov != "groq":
            raise ValueError("That looks like a Groq key (gsk_...). Select Groq as the provider.")
        if (key.startswith("AIzaSy") or key.startswith("AQ.")) and prov != "gemini":
            raise ValueError("That looks like a Google Gemini key. Select Google Gemini as the provider.")
        if key.startswith("sk-") and not key.startswith("sk-or-v1-") and not key.startswith("sk-ant-") and prov != "openai":
            raise ValueError("That looks like an OpenAI key (sk-...). Select OpenAI as the provider.")
        return prov, key

    @classmethod
    def _list_raw_rows(cls, user_id: str) -> List[Dict[str, Any]]:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            return []
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.list_user_api_keys(user_id=clean_uid)
            except Exception as exc:
                _history_logger.warning(f"Supabase list_user_api_keys fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                rows = conn.execute(
                    "SELECT id, user_id, provider, key_hash, encrypted_key, masked_key, created_at "
                    "FROM user_api_keys WHERE user_id = ? ORDER BY id ASC",
                    (clean_uid,),
                ).fetchall()
                return [dict(r) for r in rows]

    @classmethod
    def _get_toggle_flag(cls, user_id: str) -> bool:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            return False
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.get_user_api_setting(user_id=clean_uid)
            except Exception as exc:
                _history_logger.warning(f"Supabase get_user_api_setting fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                row = conn.execute(
                    "SELECT use_own_api FROM user_api_settings WHERE user_id = ?",
                    (clean_uid,),
                ).fetchone()
                return bool(row["use_own_api"]) if row else False

    @classmethod
    def _set_toggle_flag(cls, user_id: str, enabled: bool) -> bool:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            raise ValueError("Sign in required.")
        if TaskHistoryDatabase._use_supabase():
            try:
                return SupabaseStore.set_user_api_setting(user_id=clean_uid, use_own_api=bool(enabled))
            except Exception as exc:
                _history_logger.warning(f"Supabase set_user_api_setting fallback to SQLite: {exc}")
        with TaskHistoryDatabase._db_lock:
            TaskHistoryDatabase.initialize()
            with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO user_api_settings (user_id, use_own_api, updated_at)
                        VALUES (?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(user_id) DO UPDATE SET
                            use_own_api = excluded.use_own_api,
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (clean_uid, 1 if enabled else 0),
                    )
        return bool(enabled)

    @classmethod
    def get_user_state(cls, user_id: str) -> Dict[str, Any]:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            return {
                "authenticated": False,
                "use_own_api": False,
                "has_all_required": False,
                "required_providers": list(cls.REQUIRED_OWN_PROVIDERS),
                "missing_required": list(cls.REQUIRED_OWN_PROVIDERS),
                "provider_counts": {p: 0 for p in cls.SUPPORTED_PROVIDERS},
                "keys": [],
            }
        rows = cls._list_raw_rows(clean_uid)
        counts = {p: 0 for p in cls.SUPPORTED_PROVIDERS}
        public_keys: List[Dict[str, Any]] = []
        for row in rows:
            prov = str(row.get("provider") or "").lower()
            if prov in counts:
                counts[prov] += 1
            public_keys.append({
                "id": row.get("id"),
                "provider": prov,
                "provider_label": cls.PROVIDER_LABELS.get(prov, prov.title()),
                "masked": row.get("masked_key") or "••••••",
                "created_at": row.get("created_at"),
            })
        missing = [p for p in cls.REQUIRED_OWN_PROVIDERS if counts.get(p, 0) < 1]
        has_all = len(missing) == 0
        toggle_on = cls._get_toggle_flag(clean_uid)
        if toggle_on and not has_all:
            toggle_on = False
            try:
                cls._set_toggle_flag(clean_uid, False)
            except Exception:
                pass
        return {
            "authenticated": True,
            "use_own_api": toggle_on,
            "has_all_required": has_all,
            "required_providers": list(cls.REQUIRED_OWN_PROVIDERS),
            "missing_required": missing,
            "provider_counts": counts,
            "keys": public_keys,
        }

    @classmethod
    def add_key(cls, *, user_id: str, provider: str, raw_key: str) -> Dict[str, Any]:
        from core_config.auth_manager import encrypt_user_api_key, hash_user_api_key, mask_api_key

        clean_uid = (user_id or "").strip()
        if not clean_uid:
            raise ValueError("Please sign in or create an account to save API keys.")
        prov, clean_key = cls.validate_provider_and_key(provider, raw_key)
        existing_rows = cls._list_raw_rows(clean_uid)
        key_hash = hash_user_api_key(clean_uid, prov, clean_key)

        for r in existing_rows:
            if r.get("provider") == prov and r.get("key_hash") == key_hash:
                state = cls.get_user_state(clean_uid)
                state["duplicate"] = True
                state["message"] = f"This {cls.PROVIDER_LABELS[prov]} key is already in your list."
                return state

        prov_count = sum(1 for r in existing_rows if r.get("provider") == prov)
        if prov_count >= cls.MAX_KEYS_PER_PROVIDER:
            raise ValueError(f"Maximum {cls.MAX_KEYS_PER_PROVIDER} keys allowed per provider ({cls.PROVIDER_LABELS[prov]}).")
        if len(existing_rows) >= cls.MAX_KEYS_PER_USER:
            raise ValueError(f"Maximum {cls.MAX_KEYS_PER_USER} saved API keys reached.")

        enc_val = encrypt_user_api_key(clean_key)
        masked = mask_api_key(clean_key)

        stored_via_supabase = False
        if TaskHistoryDatabase._use_supabase():
            try:
                SupabaseStore.add_user_api_key(
                    user_id=clean_uid,
                    provider=prov,
                    key_hash=key_hash,
                    encrypted_key=enc_val,
                    masked_key=masked,
                )
                stored_via_supabase = True
            except Exception as exc:
                _history_logger.warning(f"Supabase add_user_api_key fallback to SQLite: {exc}")

        if not stored_via_supabase:
            with TaskHistoryDatabase._db_lock:
                TaskHistoryDatabase.initialize()
                with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                    with conn:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO user_api_keys (user_id, provider, key_hash, encrypted_key, masked_key)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (clean_uid, prov, key_hash, enc_val, masked),
                        )

        state = cls.get_user_state(clean_uid)
        state["duplicate"] = False
        state["added_provider"] = prov
        state["message"] = f"Added {cls.PROVIDER_LABELS[prov]} API key ({masked})."
        return state

    @classmethod
    def delete_key(cls, *, user_id: str, key_id: int) -> Dict[str, Any]:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            raise ValueError("Please sign in to manage your API keys.")
        was_toggle_on = cls._get_toggle_flag(clean_uid)

        deleted = False
        supabase_handled = False
        if TaskHistoryDatabase._use_supabase():
            try:
                deleted = SupabaseStore.delete_user_api_key(user_id=clean_uid, key_id=int(key_id))
                supabase_handled = True
            except Exception as exc:
                _history_logger.warning(f"Supabase delete_user_api_key fallback to SQLite: {exc}")
        if not supabase_handled:
            with TaskHistoryDatabase._db_lock:
                TaskHistoryDatabase.initialize()
                with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                    with conn:
                        cur = conn.execute(
                            "DELETE FROM user_api_keys WHERE id = ? AND user_id = ?",
                            (int(key_id), clean_uid),
                        )
                        deleted = cur.rowcount > 0

        state = cls.get_user_state(clean_uid)
        state["deleted"] = deleted
        state["auto_disabled_toggle"] = bool(was_toggle_on and not state["use_own_api"])
        return state

    @classmethod
    def set_use_own_api(cls, *, user_id: str, enabled: bool) -> Dict[str, Any]:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            raise ValueError("Please sign in or create an account to use your own API keys.")
        state = cls.get_user_state(clean_uid)
        if enabled and not state["has_all_required"]:
            missing_labels = [cls.PROVIDER_LABELS.get(p, p) for p in state["missing_required"]]
            raise ValueError(
                f"To turn ON Use My Own API, add all 3 required keys (Gemini, Groq, OpenRouter). Missing: {', '.join(missing_labels)}."
            )
        cls._set_toggle_flag(clean_uid, bool(enabled))
        return cls.get_user_state(clean_uid)

    @classmethod
    def get_decrypted_key_by_id(cls, *, user_id: str, key_id: int) -> Optional[Dict[str, str]]:
        from core_config.auth_manager import decrypt_user_api_key

        clean_uid = (user_id or "").strip()
        if not clean_uid:
            return None
        row = None
        supabase_handled = False
        if TaskHistoryDatabase._use_supabase():
            try:
                row = SupabaseStore.get_user_api_key_by_id(user_id=clean_uid, key_id=int(key_id))
                supabase_handled = True
            except Exception as exc:
                _history_logger.warning(f"Supabase get_user_api_key_by_id fallback to SQLite: {exc}")
        if not supabase_handled:
            with TaskHistoryDatabase._db_lock:
                TaskHistoryDatabase.initialize()
                with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
                    db_row = conn.execute(
                        "SELECT id, user_id, provider, encrypted_key, masked_key FROM user_api_keys WHERE id = ? AND user_id = ?",
                        (int(key_id), clean_uid),
                    ).fetchone()
                    row = dict(db_row) if db_row else None
        if not row or str(row.get("user_id") or "") != clean_uid:
            return None
        plain = decrypt_user_api_key(str(row.get("encrypted_key") or ""))
        if not plain:
            return None
        return {
            "provider": str(row.get("provider") or "").lower(),
            "key": plain,
            "masked": str(row.get("masked_key") or ""),
        }

    @classmethod
    def get_execution_key_bundle(cls, user_id: Optional[str]) -> Dict[str, Any]:
        from core_config.auth_manager import decrypt_user_api_key

        clean_uid = (user_id or "").strip()
        empty_keys: Dict[str, List[str]] = {p: [] for p in cls.SUPPORTED_PROVIDERS}
        if not clean_uid:
            return {
                "use_own_api": False,
                "has_all_required": False,
                "missing_required": list(cls.REQUIRED_OWN_PROVIDERS),
                "keys": empty_keys,
            }
        rows = cls._list_raw_rows(clean_uid)
        for row in rows:
            prov = str(row.get("provider") or "").lower()
            if prov not in empty_keys:
                continue
            try:
                plain = decrypt_user_api_key(str(row.get("encrypted_key") or ""))
            except Exception:
                plain = ""
            if plain:
                empty_keys[prov].append(plain)
        missing = [p for p in cls.REQUIRED_OWN_PROVIDERS if len(empty_keys.get(p, [])) < 1]
        has_all = len(missing) == 0
        toggle_on = cls._get_toggle_flag(clean_uid)
        if toggle_on and not has_all:
            toggle_on = False
            try:
                cls._set_toggle_flag(clean_uid, False)
            except Exception:
                pass
        return {
            "use_own_api": toggle_on,
            "has_all_required": has_all,
            "missing_required": missing,
            "keys": empty_keys,
        }

    @classmethod
    def resolve_execution_key_context(
        cls,
        *,
        user_id: Optional[str],
        client_use_own_api: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Resolve whether a run/chat must strictly use isolated user keys or server defaults."""
        clean_uid = (user_id or "").strip() or None
        if not clean_uid:
            if client_use_own_api is True:
                raise PermissionError("Please sign in or create an account to use your own API keys.")
            return {"strict_explicit_only": False, "explicit_keys": None}

        bundle = cls.get_execution_key_bundle(clean_uid)
        db_use_own = bool(bundle.get("use_own_api"))

        if client_use_own_api is True and not db_use_own:
            if not bundle.get("has_all_required"):
                missing_labels = [cls.PROVIDER_LABELS.get(p, p) for p in bundle.get("missing_required", [])]
                raise ValueError(
                    f"Use My Own API requires Google Gemini, Groq, and OpenRouter keys. Missing: {', '.join(missing_labels)}."
                )
            raise ValueError("Use My Own API is turned OFF on your account. Turn it ON in API Keys or refresh.")

        if db_use_own:
            if not bundle.get("has_all_required"):
                missing_labels = [cls.PROVIDER_LABELS.get(p, p) for p in bundle.get("missing_required", [])]
                raise ValueError(
                    f"Use My Own API requires Google Gemini, Groq, and OpenRouter keys. Missing: {', '.join(missing_labels)}."
                )
            return {"strict_explicit_only": True, "explicit_keys": bundle["keys"]}

        return {"strict_explicit_only": False, "explicit_keys": None}
