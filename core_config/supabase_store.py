import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from core_config.environment_loader import ConfigRegistry

logger = logging.getLogger("web_agent.supabase")


class SupabaseStore:
    """Lightweight PostgREST client for Supabase persistence (task_history, handoff_history, attached_documents)."""

    _TIMEOUT_S = 4.0
    _AUTH_COOLDOWN_S = 60.0
    _auth_blocked_until: float = 0.0
    _auth_warned: bool = False

    @classmethod
    def _credentials(cls) -> Optional[Tuple[str, str]]:
        url = ConfigRegistry.lookup_secret("SUPABASE_URL")
        key = (
            ConfigRegistry.lookup_secret("SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY")
            or ConfigRegistry.lookup_secret("SUPABASE_ANON_KEY")
        )
        if not url or not key:
            return None
        return url.rstrip("/"), key

    @classmethod
    def is_configured(cls) -> bool:
        return cls._credentials() is not None

    @classmethod
    def is_available(cls) -> bool:
        return cls.is_configured() and time.monotonic() >= cls._auth_blocked_until

    @classmethod
    def _request(
        cls,
        method: str,
        table: str,
        *,
        params: Optional[Dict[str, str]] = None,
        json_body: Any = None,
        prefer: Optional[str] = None,
    ) -> Any:
        creds = cls._credentials()
        if creds is None:
            raise RuntimeError("Supabase is not configured.")
        if time.monotonic() < cls._auth_blocked_until:
            raise RuntimeError("Supabase temporarily skipped after 401/403 authorization failure.")
        base_url, api_key = creds
        headers = {
            "apikey": api_key,
            "Content-Type": "application/json",
        }
        # Only legacy JWT keys (eyJ...) belong in Authorization Bearer;
        # new Supabase keys (sb_secret_... / sb_publishable_...) authenticate via apikey alone.
        if not api_key.startswith("sb_") and api_key.count(".") == 2:
            headers["Authorization"] = f"Bearer {api_key}"
        if prefer:
            headers["Prefer"] = prefer

        endpoint = f"{base_url}/rest/v1/{table}"
        with httpx.Client(timeout=cls._TIMEOUT_S) as client:
            resp = client.request(method, endpoint, params=params, json=json_body, headers=headers)
            if getattr(resp, "status_code", 200) in (401, 403):
                cls._auth_blocked_until = time.monotonic() + cls._AUTH_COOLDOWN_S
                if not cls._auth_warned:
                    cls._auth_warned = True
                    body_preview = (getattr(resp, "text", "") or "").strip()[:300]
                    lower_body = body_preview.lower()
                    if "42501" in lower_body or "permission denied for table" in lower_body:
                        remediation = (
                            "Run deployment/supabase_schema.sql in your Supabase SQL Editor "
                            "to grant table privileges to service_role and disable RLS."
                        )
                    else:
                        remediation = (
                            "Check SUPABASE_SERVICE_ROLE_KEY (use service_role / sb_secret_, not anon/publishable) "
                            "or run deployment/supabase_schema.sql."
                        )
                    logger.warning(
                        "Supabase HTTP %s on %s (%s). %s Cooling down for %.0fs.",
                        resp.status_code,
                        table,
                        body_preview,
                        remediation,
                        cls._AUTH_COOLDOWN_S,
                    )
            resp.raise_for_status()
            cls._auth_blocked_until = 0.0
            if not resp.content:
                return None
            return resp.json()

    # ------------------------------------------------------------------
    # Task History
    # ------------------------------------------------------------------
    @classmethod
    def record_task(cls, task_text: str, succeeded: bool) -> None:
        cleaned = (task_text or "").strip()
        if not cleaned:
            return
        cls._request(
            "POST",
            "task_history",
            json_body={"task": cleaned, "succeeded": bool(succeeded)},
            prefer="return=minimal",
        )
        # Keep only the latest 10 rows
        rows = cls._request(
            "GET",
            "task_history",
            params={"select": "id", "order": "id.desc", "offset": "10", "limit": "50"},
        )
        if isinstance(rows, list) and rows:
            stale_ids = ",".join(str(r["id"]) for r in rows if "id" in r)
            if stale_ids:
                cls._request(
                    "DELETE",
                    "task_history",
                    params={"id": f"in.({stale_ids})"},
                )

    @classmethod
    def get_recent_tasks(cls, limit: int = 10) -> List[Dict[str, Any]]:
        safe_limit = max(1, int(limit))
        rows = cls._request(
            "GET",
            "task_history",
            params={
                "select": "id,task,succeeded,created_at",
                "order": "id.desc",
                "limit": str(safe_limit),
            },
        )
        if not isinstance(rows, list):
            return []
        return [
            {
                "id": row.get("id"),
                "task": row.get("task", ""),
                "succeeded": bool(row.get("succeeded")),
                "created_at": row.get("created_at"),
            }
            for row in rows
        ]

    @classmethod
    def clear_tasks(cls) -> None:
        cls._request("DELETE", "task_history", params={"id": "gte.0"})

    # ------------------------------------------------------------------
    # Handoff History
    # ------------------------------------------------------------------
    @classmethod
    def save_handoff_snapshot(
        cls,
        run_key: str,
        task_text: str,
        active_provider: str,
        active_model: str,
        steps: List[Dict[str, Any]],
        switches: List[Dict[str, Any]],
    ) -> None:
        if not run_key:
            return
        cls._request(
            "POST",
            "handoff_history",
            params={"on_conflict": "run_key"},
            json_body={
                "run_key": run_key,
                "task": (task_text or "").strip(),
                "active_provider": active_provider,
                "active_model": active_model,
                "steps_json": json.dumps(steps, ensure_ascii=False, default=str),
                "switches_json": json.dumps(switches, ensure_ascii=False, default=str),
            },
            prefer="resolution=merge-duplicates,return=minimal",
        )
        rows = cls._request(
            "GET",
            "handoff_history",
            params={
                "select": "run_key",
                "run_key": "not.like.__ctrl__%",
                "order": "updated_at.desc",
                "offset": "10",
                "limit": "50",
            },
        )
        if isinstance(rows, list) and rows:
            for stale in rows:
                rk = stale.get("run_key")
                if rk:
                    cls._request("DELETE", "handoff_history", params={"run_key": f"eq.{rk}"})

    # ------------------------------------------------------------------
    # Serverless Cross-Instance Control Signals
    # ------------------------------------------------------------------
    @classmethod
    def publish_control_signal(cls, run_token: str, signal_name: str) -> None:
        clean_token = (run_token or "").strip()
        clean_signal = (signal_name or "").strip()
        if not clean_token or not clean_signal:
            return
        run_key = f"__ctrl__{clean_token}__{clean_signal}"
        cls._request(
            "POST",
            "handoff_history",
            params={"on_conflict": "run_key"},
            json_body={
                "run_key": run_key,
                "task": clean_signal,
                "active_provider": "control",
                "active_model": "1",
                "steps_json": "[]",
                "switches_json": "[]",
            },
            prefer="resolution=merge-duplicates,return=minimal",
        )

    @classmethod
    def check_control_signal(cls, run_token: str, signal_name: str) -> bool:
        clean_token = (run_token or "").strip()
        clean_signal = (signal_name or "").strip()
        if not clean_token or not clean_signal:
            return False
        run_key = f"__ctrl__{clean_token}__{clean_signal}"
        rows = cls._request(
            "GET",
            "handoff_history",
            params={"select": "run_key", "run_key": f"eq.{run_key}", "limit": "1"},
        )
        return isinstance(rows, list) and len(rows) > 0

    @classmethod
    def clear_control_signals(cls, run_token: str) -> None:
        clean_token = (run_token or "").strip()
        if not clean_token:
            return
        cls._request(
            "DELETE",
            "handoff_history",
            params={"run_key": f"like.__ctrl__{clean_token}__*"},
        )

    @classmethod
    def get_handoff_snapshot(cls, run_key: str) -> Optional[Dict[str, Any]]:
        if not run_key:
            return None
        rows = cls._request(
            "GET",
            "handoff_history",
            params={
                "select": "run_key,task,active_provider,active_model,steps_json,switches_json,updated_at",
                "run_key": f"eq.{run_key}",
                "limit": "1",
            },
        )
        if not isinstance(rows, list) or not rows:
            return None
        row = rows[0]
        try:
            steps = json.loads(row.get("steps_json") or "[]")
        except (TypeError, ValueError):
            steps = []
        try:
            switches = json.loads(row.get("switches_json") or "[]")
        except (TypeError, ValueError):
            switches = []
        return {
            "run_key": row.get("run_key"),
            "task": row.get("task", ""),
            "active_provider": row.get("active_provider", ""),
            "active_model": row.get("active_model", ""),
            "steps": steps if isinstance(steps, list) else [],
            "switches": switches if isinstance(switches, list) else [],
            "updated_at": row.get("updated_at"),
        }

    # ------------------------------------------------------------------
    # Attached Document State
    # ------------------------------------------------------------------
    @classmethod
    def save_attached_document(
        cls,
        *,
        doc_id: Optional[str],
        filename: Optional[str],
        content: str,
        size_bytes: int,
        line_count: int,
        field_count: int,
        use_document: bool,
        slot_key: str = "default",
    ) -> None:
        cls._request(
            "POST",
            "attached_documents",
            params={"on_conflict": "slot_key"},
            json_body={
                "slot_key": slot_key,
                "doc_id": doc_id,
                "filename": filename,
                "content": content,
                "size_bytes": int(size_bytes),
                "line_count": int(line_count),
                "field_count": int(field_count),
                "use_document": bool(use_document),
            },
            prefer="resolution=merge-duplicates,return=minimal",
        )

    @classmethod
    def get_attached_document(cls, slot_key: str = "default") -> Optional[Dict[str, Any]]:
        rows = cls._request(
            "GET",
            "attached_documents",
            params={
                "select": "slot_key,doc_id,filename,content,size_bytes,line_count,field_count,use_document,updated_at",
                "slot_key": f"eq.{slot_key}",
                "limit": "1",
            },
        )
        if not isinstance(rows, list) or not rows:
            return None
        return rows[0]
