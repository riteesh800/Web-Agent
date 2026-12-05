import asyncio
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ALLOWED_DOCUMENT_EXTENSIONS = frozenset({".txt", ".md"})
MAX_DOCUMENT_BYTES = 512 * 1024  # 512 KB
MAX_PROMPT_DOCUMENT_CHARS = 12_000
MAX_PREVIEW_CHARS = 2_000

MISSING_INFO_WARNING_TEMPLATE = (
    "I don't know this information. Please enter it there in your browser and press Continue — "
    "I will continue my work."
)


def validate_document_payload(filename: str, payload: bytes | str) -> Tuple[str, str, int]:
    """Validate an uploaded .txt or .md document and return (clean_filename, decoded_text, size_bytes)."""
    raw_name = (filename or "").strip()
    if not raw_name:
        raise ValueError("Document filename is required.")

    clean_name = Path(raw_name.replace("\\", "/")).name.strip()
    if not clean_name:
        raise ValueError("Invalid document filename.")

    ext = Path(clean_name).suffix.lower()
    if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
        raise ValueError("Only .txt or .md files are supported.")

    if isinstance(payload, bytes):
        raw_bytes = payload
    elif isinstance(payload, str):
        raw_bytes = payload.encode("utf-8")
    else:
        raise ValueError("Unsupported document payload type.")

    size_bytes = len(raw_bytes)
    if size_bytes == 0:
        raise ValueError("Uploaded document is empty.")
    if size_bytes > MAX_DOCUMENT_BYTES:
        raise ValueError(f"Document exceeds maximum allowed size ({MAX_DOCUMENT_BYTES // 1024} KB).")
    if b"\x00" in raw_bytes:
        raise ValueError("Binary file content is not allowed; upload a plain text .txt or .md file.")

    try:
        decoded_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Document must be valid UTF-8 plain text (.txt or .md).") from exc

    normalized = decoded_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        raise ValueError("Uploaded document contains no readable text.")

    return clean_name, normalized, size_bytes


def parse_document_entries(content: str) -> List[Dict[str, str]]:
    """Extract obvious key-value pairs for UI summary counts without constraining freeform text."""
    entries: List[Dict[str, str]] = []
    kv_pattern = re.compile(r"^\s*(?:[-*+]\s+)?(?:\*\*)?([^=:\n]{1,120}?)(?:\*\*)?\s*[:=]\s*(.+?)\s*$")
    for line in (content or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = kv_pattern.match(stripped)
        if match:
            key = match.group(1).strip()
            val = match.group(2).strip()
            if key and val:
                entries.append({"key": key, "value": val})
    return entries


class _DocumentSlot:
    """Isolated per-user or per-slot document state."""

    def __init__(self):
        self.doc_id: Optional[str] = None
        self.filename: Optional[str] = None
        self.content: str = ""
        self.size_bytes: int = 0
        self.line_count: int = 0
        self.field_count: int = 0
        self.use_document: bool = False
        self.uploaded_at: Optional[float] = None
        self.last_hydrate_ts: float = 0.0


def slot_key_for_user(user_id: Optional[str]) -> Optional[str]:
    clean_uid = (user_id or "").strip()
    if not clean_uid:
        return None
    return f"user:{clean_uid}"


class AttachedDocumentStore:
    """Thread-safe store managing isolated per-user .txt/.md document slots and toggles."""

    _instance: Optional["AttachedDocumentStore"] = None
    _init_lock = threading.Lock()

    def __init__(self):
        self._lock = threading.RLock()
        self._slots: Dict[str, _DocumentSlot] = {}
        self._toggle_listener: Optional[Callable[[bool], None]] = None
        self._allow_supabase_sync: bool = True

    def _get_slot(self, slot_key: Optional[str] = "default") -> _DocumentSlot:
        key = (slot_key or "default").strip() or "default"
        slot = self._slots.get(key)
        if slot is None:
            slot = _DocumentSlot()
            self._slots[key] = slot
        return slot

    @property
    def doc_id(self) -> Optional[str]:
        return self._get_slot("default").doc_id

    @property
    def use_document(self) -> bool:
        return self._get_slot("default").use_document

    @classmethod
    def get_store(cls) -> "AttachedDocumentStore":
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = AttachedDocumentStore()
        return cls._instance

    def _sync_to_supabase(self, slot_key: str = "default") -> None:
        if not self._allow_supabase_sync:
            return
        slot = self._get_slot(slot_key)
        try:
            from core_config.supabase_store import SupabaseStore
            if not SupabaseStore.is_available():
                return
            if not slot.doc_id or not slot.content:
                SupabaseStore.delete_attached_document(slot_key=slot_key)
            else:
                SupabaseStore.save_attached_document(
                    doc_id=slot.doc_id,
                    filename=slot.filename,
                    content=slot.content,
                    size_bytes=slot.size_bytes,
                    line_count=slot.line_count,
                    field_count=slot.field_count,
                    use_document=slot.use_document,
                    slot_key=slot_key,
                )
        except Exception:
            pass

    def _delete_from_supabase(self, slot_key: str = "default") -> None:
        if not self._allow_supabase_sync:
            return
        try:
            from core_config.supabase_store import SupabaseStore
            if SupabaseStore.is_available():
                SupabaseStore.delete_attached_document(slot_key=slot_key)
        except Exception:
            pass

    def _hydrate_from_supabase_if_needed(self, slot_key: str = "default") -> _DocumentSlot:
        slot = self._get_slot(slot_key)
        if not self._allow_supabase_sync or slot.doc_id:
            return slot
        now = time.monotonic()
        if slot.last_hydrate_ts and (now - slot.last_hydrate_ts) < 3.0:
            return slot
        slot.last_hydrate_ts = now
        try:
            from core_config.supabase_store import SupabaseStore
            if not SupabaseStore.is_available():
                return slot
            remote = SupabaseStore.get_attached_document(slot_key=slot_key)
            if not remote:
                return slot
            if remote.get("doc_id") and remote.get("content"):
                slot.doc_id = remote.get("doc_id")
                slot.filename = remote.get("filename")
                slot.content = remote.get("content") or ""
                slot.size_bytes = int(remote.get("size_bytes") or 0)
                slot.line_count = int(remote.get("line_count") or 0)
                slot.field_count = int(remote.get("field_count") or 0)
                slot.use_document = bool(remote.get("use_document"))
        except Exception:
            pass
        return slot

    def register_toggle_listener(self, listener: Optional[Callable[[bool], None]]):
        with self._lock:
            self._toggle_listener = listener

    def set_document(self, filename: str, payload: bytes | str, slot_key: str = "default") -> Dict[str, Any]:
        clean_name, normalized_text, size_bytes = validate_document_payload(filename, payload)
        lines = [ln for ln in normalized_text.splitlines() if ln.strip()]
        entries = parse_document_entries(normalized_text)
        key = (slot_key or "default").strip() or "default"
        with self._lock:
            slot = self._get_slot(key)
            slot.doc_id = f"doc_{uuid.uuid4().hex[:12]}"
            slot.filename = clean_name
            slot.content = normalized_text
            slot.size_bytes = size_bytes
            slot.line_count = len(lines)
            slot.field_count = len(entries)
            slot.uploaded_at = time.time()
            self._sync_to_supabase(key)
            return self.get_status(slot_key=key)

    def clear_document(self, slot_key: str = "default") -> Dict[str, Any]:
        """Permanently delete the document from memory and database (unrecoverable)."""
        key = (slot_key or "default").strip() or "default"
        with self._lock:
            self._slots.pop(key, None)
            fresh = self._get_slot(key)
            fresh.last_hydrate_ts = time.monotonic()
            self._delete_from_supabase(key)
            return self.get_status(slot_key=key)

    def set_use_document(self, enabled: bool, slot_key: str = "default") -> Dict[str, Any]:
        new_flag = bool(enabled)
        listener: Optional[Callable[[bool], None]] = None
        changed = False
        key = (slot_key or "default").strip() or "default"
        with self._lock:
            slot = self._hydrate_from_supabase_if_needed(key)
            changed = slot.use_document != new_flag
            slot.use_document = new_flag
            listener = self._toggle_listener
            if slot.doc_id and slot.content:
                self._sync_to_supabase(key)
            status = self.get_status(slot_key=key)
        if changed and listener is not None:
            try:
                listener(new_flag)
            except Exception:
                pass
        return status

    def is_enabled(self, slot_key: str = "default") -> bool:
        key = (slot_key or "default").strip() or "default"
        with self._lock:
            slot = self._hydrate_from_supabase_if_needed(key)
            return slot.use_document

    def get_document_snapshot(self, expected_doc_id: Optional[str] = None, slot_key: str = "default") -> Optional[Dict[str, Any]]:
        """Return document payload if one exists (and matches expected_doc_id when supplied)."""
        key = (slot_key or "default").strip() or "default"
        with self._lock:
            slot = self._hydrate_from_supabase_if_needed(key)
            if not slot.doc_id or not slot.content:
                return None
            if expected_doc_id and expected_doc_id != slot.doc_id:
                return None
            return {
                "doc_id": slot.doc_id,
                "filename": slot.filename or "document.txt",
                "content": slot.content,
                "size_bytes": slot.size_bytes,
                "line_count": slot.line_count,
                "field_count": slot.field_count,
                "use_document": slot.use_document,
            }

    def get_active_document(self, expected_doc_id: Optional[str] = None, slot_key: str = "default") -> Optional[Dict[str, Any]]:
        """Return the document ONLY when use_document toggle is ON."""
        key = (slot_key or "default").strip() or "default"
        with self._lock:
            slot = self._hydrate_from_supabase_if_needed(key)
            if not slot.use_document:
                return None
            return self.get_document_snapshot(expected_doc_id=expected_doc_id, slot_key=key)

    def get_status(self, slot_key: str = "default") -> Dict[str, Any]:
        key = (slot_key or "default").strip() or "default"
        with self._lock:
            slot = self._hydrate_from_supabase_if_needed(key)
            has_doc = bool(slot.doc_id and slot.content)
            preview = ""
            if has_doc:
                preview = (
                    slot.content[:MAX_PREVIEW_CHARS] + "\n...[truncated preview]..."
                    if len(slot.content) > MAX_PREVIEW_CHARS
                    else slot.content
                )
            return {
                "has_document": has_doc,
                "doc_id": slot.doc_id,
                "filename": slot.filename,
                "size_bytes": slot.size_bytes,
                "line_count": slot.line_count,
                "field_count": slot.field_count,
                "preview": preview,
                "use_document": slot.use_document,
            }

    def reset(self):
        with self._lock:
            self._slots.clear()
            self._toggle_listener = None
            self._allow_supabase_sync = False


class MissingInfoCoordinator:
    """Coordinates pausing the browser agent when website questions are missing from the attached document."""

    _instance: Optional["MissingInfoCoordinator"] = None

    def __init__(self):
        self.active_gate: Optional[asyncio.Event] = None
        self.is_waiting: bool = False
        self.last_missing_fields: str = ""
        self.last_message: str = ""
        self.run_token: Optional[str] = None
        self._listener: Optional[Callable[[Dict[str, Any]], None]] = None

    @classmethod
    def get_coordinator(cls) -> "MissingInfoCoordinator":
        if cls._instance is None:
            cls._instance = MissingInfoCoordinator()
        return cls._instance

    def register_listener(self, listener: Optional[Callable[[Dict[str, Any]], None]]):
        self._listener = listener

    def set_run_token(self, run_token: Optional[str]) -> None:
        self.run_token = (run_token or "").strip() or None

    async def _wait_for_gate_or_remote_signal(self) -> None:
        assert self.active_gate is not None
        if not self.run_token:
            await self.active_gate.wait()
            return
        from core_config.environment_loader import is_serverless_environment
        from core_config.supabase_store import SupabaseStore
        if not (is_serverless_environment() and SupabaseStore.is_available()):
            await self.active_gate.wait()
            return
        while not self.active_gate.is_set() and SupabaseStore.is_available():
            try:
                await asyncio.wait_for(self.active_gate.wait(), timeout=1.2)
                return
            except asyncio.TimeoutError:
                if not SupabaseStore.is_available():
                    break
                try:
                    signaled = await asyncio.to_thread(
                        SupabaseStore.check_control_signal,
                        self.run_token,
                        "continue_missing_info",
                    )
                    if signaled:
                        self.resolve_continue()
                        return
                except Exception:
                    pass
        if not self.active_gate.is_set():
            await self.active_gate.wait()

    async def pause_for_missing_info(self, missing_fields: str = "", details: str = "", slot_key: str = "default") -> str:
        clean_fields = (missing_fields or "").strip() or "Unspecified question/field"
        clean_details = (details or "").strip()
        resolved_slot = (slot_key or "default").strip() or "default"
        warning_message = MISSING_INFO_WARNING_TEMPLATE

        self.is_waiting = True
        self.last_missing_fields = clean_fields
        self.last_message = warning_message
        self.active_gate = asyncio.Event()

        if self._listener:
            try:
                self._listener({
                    "type": "missing_info_required",
                    "missing_fields": clean_fields,
                    "details": clean_details,
                    "message": warning_message,
                })
            except Exception:
                pass

        try:
            await self._wait_for_gate_or_remote_signal()
            if not AttachedDocumentStore.get_store().is_enabled(slot_key=resolved_slot):
                return (
                    "User pressed Continue and Attached Document Mode is now OFF. "
                    "Re-inspect the page DOM without overwriting user-entered fields and continue the task normally."
                )
            return (
                "User entered the missing information in the browser and pressed Continue. "
                "Re-inspect the current page DOM immediately (do NOT overwrite any fields the user filled in) "
                "and continue completing the remaining workflow."
            )
        finally:
            self.is_waiting = False
            self.active_gate = None

    def resolve_continue(self) -> bool:
        if self.active_gate and not self.active_gate.is_set():
            self.active_gate.set()
            if self._listener:
                try:
                    self._listener({
                        "type": "missing_info_completed",
                        "text": "▶ Continue clicked — resuming browser agent...",
                    })
                except Exception:
                    pass
            return True
        return False

    def reset(self):
        if self.active_gate and not self.active_gate.is_set():
            self.active_gate.set()
        self.is_waiting = False
        self.active_gate = None
        self.last_missing_fields = ""
        self.last_message = ""
        self.run_token = None


def format_attached_document_block(filename: str, content: str) -> str:
    """Format attached document text safely for LLM system instructions."""
    clean_name = filename or "attached_document.txt"
    text = (content or "").strip()
    truncated_note = ""
    if len(text) > MAX_PROMPT_DOCUMENT_CHARS:
        text = text[:MAX_PROMPT_DOCUMENT_CHARS]
        truncated_note = (
            "\n[Document truncated for prompt size — call top-level tool `read_attached_document()` "
            "to inspect the full document content.]"
        )
    return (
        f"<ATTACHED_DOCUMENT filename=\"{clean_name}\">\n"
        f"{text}{truncated_note}\n"
        f"</ATTACHED_DOCUMENT>"
    )


def build_document_guided_directives(base_directives: str, filename: str, content: str) -> str:
    """Append strict attached-document form-filling instructions onto base browser directives."""
    doc_block = format_attached_document_block(filename, content)
    section = (
        "\n\n8. ATTACHED DOCUMENT FORM-FILLING MODE (ACTIVE):\n"
        "   The user has turned ON 'Use attached document to fill details'.\n"
        "   - Use the attached document below (and call `read_attached_document` whenever needed) as the authoritative "
        "source for answering questions and filling forms on websites.\n"
        "   - Match fields semantically even if labels or spelling differ slightly (for example: "
        "'data of birth' -> Date of Birth, 'pasword' -> Password, '10th marks' -> Class 10 Marks / Percentage, "
        "'are you ready to relocate = no' -> Willing to relocate = No).\n"
        "   - Format values to match the website's input control without altering the underlying fact "
        "(e.g., convert a date to YYYY-MM-DD when filling a native HTML `<input type=\"date\">`; select matching radio/checkbox/dropdown options).\n"
        "   - STRICT ANTI-FABRICATION RULE: NEVER guess, invent, or fill random/dummy values for any website question or form field "
        "whose answer is NOT in the attached document (and was NOT explicitly given in the user's task message).\n"
        "   - MISSING INFORMATION WORKFLOW:\n"
        "     1) First, fill ALL fields/questions on the current page whose answers ARE in the attached document (or task message).\n"
        "     2) Check all visible/required form fields or questions on the page that still need an answer.\n"
        "     3) If ANY website question/field is NOT answered in the attached document (or task message):\n"
        "        - Leave that missing field blank (do NOT invent an answer and do NOT submit the form yet).\n"
        "        - Immediately call the TOP-LEVEL AGENT TOOL `pause_for_missing_document_info` "
        "(with `missing_fields` listing the exact missing question/field names and `details` explaining what is needed).\n"
        "        - CRITICAL TOOL RULE: `read_attached_document` and `pause_for_missing_document_info` are TOP-LEVEL AGENT TOOLS "
        "(like `finish` and `pause_for_human_verification`), NOT Python functions inside `python(...)`.\n"
        "     4) After the user enters the missing info in the browser and clicks Continue, re-inspect the page DOM (`bu.state()` / JS check), "
        "DO NOT overwrite any values the user typed/selected, and continue filling/submitting or advancing to the next step.\n\n"
        f"{doc_block}"
    )
    return f"{base_directives}{section}"
