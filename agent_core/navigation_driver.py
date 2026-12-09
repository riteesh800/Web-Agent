import asyncio
import ctypes
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

from core_config.environment_loader import ConfigRegistry, configure_serverless_runtime_dirs, is_serverless_environment

configure_serverless_runtime_dirs()

from browser_use import Agent, Browser, Controller
from browser_use.agent.loop import last_text

from .document_context import AttachedDocumentStore, MissingInfoCoordinator
from .provider_failover import construct_agent_llm, analyze_provider_exception

_LAST_INSPECT_OPEN_TS: float = 0.0
_INSPECT_OPEN_COOLDOWN_S: float = 15.0
REPL_HELPERS_DIR = Path(__file__).resolve().parent / "repl_helpers"


def configure_repl_helpers_env() -> Path:
    """Ensure browser-harness loads our resilient REPL helpers (smart_click, dom_overview, inspect_visual_grid)."""
    if is_serverless_environment():
        bh_home = configure_serverless_runtime_dirs()
        if bh_home is not None:
            writable_ws = bh_home / "agent-workspace"
            writable_ws.mkdir(parents=True, exist_ok=True)
            src_helpers = REPL_HELPERS_DIR / "agent_helpers.py"
            if src_helpers.is_file():
                try:
                    shutil.copy2(src_helpers, writable_ws / "agent_helpers.py")
                except OSError:
                    pass
            os.environ["BH_AGENT_WORKSPACE"] = str(writable_ws)
            return writable_ws
    if REPL_HELPERS_DIR.is_dir():
        os.environ.setdefault("BH_AGENT_WORKSPACE", str(REPL_HELPERS_DIR))
    return REPL_HELPERS_DIR


def prepare_agent_workspace(workspace_dir: Optional[Path] = None) -> Path:
    """Create or populate an Agent workspace with .browser-use/agent-workspace/agent_helpers.py."""
    ws = Path(workspace_dir) if workspace_dir is not None else Path(tempfile.mkdtemp(prefix="web-agent-ws-"))
    target_dir = ws / ".browser-use" / "agent-workspace"
    target_dir.mkdir(parents=True, exist_ok=True)
    src_helpers = REPL_HELPERS_DIR / "agent_helpers.py"
    if src_helpers.is_file():
        shutil.copy2(src_helpers, target_dir / "agent_helpers.py")
    return ws


configure_repl_helpers_env()

BROWSER_SPEED_DIRECTIVES = (
    "HIGH-SPEED & COMPLETE-EXECUTION BROWSING INSTRUCTIONS:\n"
    "1. ZERO-SKIPPING TASK CHECKLIST (MANDATORY):\n"
    "   - On Step 1 in the SAME first `python(...)` cell, parse EVERY requirement and constraint from the user's request into `task_plan` "
    "(login/email account, city/nearest venue/place, item/format/language, quantity/people count, price/budget limit, "
    "quality/seat preference, and exact stopping page/gate) AND immediately perform the first navigation (`goto_url(...)` / search URL) "
    "so zero step is spent only planning.\n"
    "   - NEVER skip any user requirement or assume a step succeeded without verifying it in the live page DOM/state. "
    "Never call `finish` / `finish_from_repl` until EVERY requested constraint is verified OR the requested stopping gate is visibly reached.\n\n"
    "2. NAVIGATION, DATES & AVOIDING URL GUESSING:\n"
    "   - For simple search/read tasks on reliable search sites (`youtube.com/results?search_query=`, "
    "`google.com/search?q=`, `en.wikipedia.org/wiki/Special:Search?search=`), direct search URLs are great.\n"
    "   - When asked to open or use a web application or an already logged-in service (even if the user casually says 'just search' or omits the domain), "
    "navigate directly to that web app's authenticated URL (or check `list_tabs()` to see if a tab for that app/account path like `/u/1/` is already open in the browser) "
    "rather than searching Google and clicking a `/about` or product marketing page that displays a generic 'Sign in' button.\n"
    "   - For Amazon (`https://www.amazon.com`) or interactive booking/checkout/food/travel sites, navigate to the site's root URL first and use its "
    "real search bar, location picker, and filters — NEVER invent deep URLs or guess date slugs from memory "
    "(check `datetime.date.today()` in Python whenever today's date is needed).\n\n"
    "3. FAST BATCHED EXECUTION & RESILIENT HELPERS:\n"
    "   - Combine known sequential setup, form fills (multiple visible `bu.type`/`bu.select` calls), and state checks in ONE `python(...)` cell, "
    "stopping right after any action that triggers navigation, popup, CAPTCHA, or final submit.\n"
    "   - `bu.click` / `bu.type` / `bu.select` / `bu.goto` already return updated page state automatically — skip redundant `screenshot()` or triple `bu.state()` calls on routine text/form steps. "
    "Never call `bu.state(max=...)` with `max > 9000`: REPL output clips at 12,000 chars and would cut off modals at the bottom of the page! "
    "Use `bu.state(max=5000)` (up to `8000` max) or `dom_overview(query='...')` (which puts open dialogs/modals FIRST and never overflows).\n"
    "   - If `bu.click(id)` fails with `Target covered`, `outside viewport`, or stale ID, immediately use `smart_click(id_or_text, text_hint='...')` "
    "(handles sticky headers/footers and reports new tabs or dialogs). Use `dismiss_overlays()` if a stray dropdown backdrop blocks clicks.\n"
    "   - Avoid blind `time.sleep()` after `bu.*` calls; use brief waits only when polling popups (`wait_for_new_tab(...)`).\n"
    "   - CRITICAL TOOL RULE: `finish` and `finish_from_repl` are TOP-LEVEL AGENT TOOLS, NOT Python functions inside `python`.\n\n"
    "4. LOGIN, ACCOUNT SWITCHING & OAUTH / GMAIL POPUPS:\n"
    "   - NEVER assume you are signed in from a guest/generic menu (e.g. 'Hi, Guest'). Verify the displayed user email/profile actually reflects the signed-in account.\n"
    "   - Before clicking 'Continue with Google' / SSO login, record `main_tab = current_tab()['targetId']` and `tabs_before = {t['targetId'] for t in list_tabs()}`.\n"
    "   - After clicking, call `popup = wait_for_new_tab(tabs_before, timeout=5.0)` and `switch_tab(popup)`! Do NOT abandon the popup early: "
    "select the requested Gmail account (or logged-in account), AND complete any follow-up OAuth consent / 'Continue' / 'Allow' / 'Confirm' buttons "
    "inside the popup, then wait ~1.5s and `switch_tab(main_tab)` to verify the main site is actually logged in.\n"
    "   - If a task asks to switch to a specific Gmail account (e.g. on Google Forms/Workspace), verify that exact email is active before submitting.\n"
    "   - If an Account Chooser ('Choose an account') lists already-signed-in accounts, select the active/requested account instead of calling `pause_for_human_verification`.\n"
    "   - If Google Sign-In shows 'Couldn't sign you in' / 'This browser or app may not be secure', report that Open Browser mode with remote debugging enabled is required.\n\n"
    "5. PROXIMITY, BUDGET MATH & VISUAL / SEAT-MAP SELECTION:\n"
    "   - NEAREST PLACE: If the user asks for the nearest venue/mall/store/branch to a mentioned place, check location/area filters on the site, "
    "and if distances aren't shown, open a quick search/maps check in another tab (`new_tab(...)`, then `switch_tab(main_tab)` back) to verify the closest venue before choosing.\n"
    "   - BUDGET & QUANTITY: When total budget `B` and quantity `N` are specified, enforce `total <= B` (`max_per_unit = B / N`). Check other showtimes/options if the first exceeds budget. "
    "At checkout/order summary, re-check the final payable total INCLUDING convenience fees/taxes; if fees push total over `B`, go back and choose a lower affordable tier.\n"
    "   - VISUAL PICKERS & SEAT MAPS: Never guess a seat/grid layout from `bu.state()` alone. ALWAYS call BOTH `inspect_visual_grid()` AND `screenshot()` "
    "on seat maps, calendars, or canvas/SVG pickers so you see screen/stage orientation, row order, legend (available vs sold/booked), and exact `(x, y)` coordinates. "
    "Select the best-experience affordable seats (center seats in middle-to-upper/optimal rows away from extreme edges/neck-strain front row; adjacent seats when `N >= 2`) "
    "and verify all `N` seats show as selected before proceeding.\n\n"
    "6. INTERMEDIATE CHECKOUT STEPS, CAPTCHAS & PAYMENT GATE STOP:\n"
    "   - When asked to reach checkout/payment (e.g. 'do not stop until payment page comes'), NEVER stop on search results, showtimes, seat selection, "
    "terms/age popups, food/add-on upsells (click Skip/Continue), contact confirmation, or order summary. Keep advancing visibly in front of the user.\n"
    "   - PAYMENT GATE STOP: Stop ONLY when the actual Payment Gateway / Payment Methods page (showing UPI / QR / Card / NetBanking / Wallets / Checkout Pay) "
    "is visibly loaded. NEVER submit actual payment or card/UPI PINs — immediately call `finish(..., success=True)` with verified details (account, venue, item/show, seats, total price, URL).\n"
    "   - HUMAN VERIFICATION RULE: Call `pause_for_human_verification` ONLY for actual human-only blockers (CAPTCHA, reCAPTCHA, Cloudflare, 2FA/phone prompt, or OTP) — "
    "NEVER call it just because an OAuth popup opened in another tab.\n\n"
    "7. ATTACHED BROWSER TAB SAFETY & REPORTING:\n"
    "   - Never close or navigate away from the Web Agent UI tab (`127.0.0.1:5000` / `localhost:5000` / deployed Web Agent UI).\n"
    "   - Conclude with a concise, verified Markdown summary matching everything actually observed."
)


class HumanVerificationCoordinator:
    _instance: Optional["HumanVerificationCoordinator"] = None

    def __init__(self):
        self.active_gate: Optional[asyncio.Event] = None
        self.is_waiting: bool = False
        self.last_reason: str = ""
        self.run_token: Optional[str] = None
        self._listener: Optional[Callable[[Dict[str, Any]], None]] = None

    @classmethod
    def get_coordinator(cls) -> "HumanVerificationCoordinator":
        if cls._instance is None:
            cls._instance = HumanVerificationCoordinator()
        return cls._instance

    def register_listener(self, listener: Optional[Callable[[Dict[str, Any]], None]]):
        self._listener = listener

    def set_run_token(self, run_token: Optional[str]) -> None:
        self.run_token = (run_token or "").strip() or None

    async def _wait_for_gate_or_remote_signal(self) -> None:
        assert self.active_gate is not None
        if not (self.run_token and is_serverless_environment()):
            await self.active_gate.wait()
            return
        from core_config.supabase_store import SupabaseStore
        if not SupabaseStore.is_available():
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
                        "resume_verification",
                    )
                    if signaled:
                        self.resolve_verification()
                        return
                except Exception:
                    pass
        if not self.active_gate.is_set():
            await self.active_gate.wait()

    async def pause_for_verification(self, reason: str = "CAPTCHA or security challenge detected on page") -> str:
        self.is_waiting = True
        self.last_reason = reason
        self.active_gate = asyncio.Event()

        if self._listener:
            try:
                self._listener({
                    "type": "verification_required",
                    "reason": reason,
                })
            except Exception:
                pass

        try:
            await self._wait_for_gate_or_remote_signal()
            return "Human verification confirmed by user. Re-inspect the page DOM and proceed with the browsing directive."
        finally:
            self.is_waiting = False
            self.active_gate = None

    def resolve_verification(self) -> bool:
        if self.active_gate and not self.active_gate.is_set():
            self.active_gate.set()
            if self._listener:
                try:
                    self._listener({
                        "type": "verification_completed",
                        "text": "Verification confirmed. Resuming browser agent...",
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
        self.last_reason = ""
        self.run_token = None


class TaskExecutionCoordinator:
    """Tracks the active browser-agent task so it can be cancelled immediately on user stop."""

    _instance: Optional["TaskExecutionCoordinator"] = None

    def __init__(self):
        self.active_task: Optional[asyncio.Task] = None
        self.stop_event: Optional[asyncio.Event] = None
        self.is_running: bool = False
        self.stop_requested: bool = False
        self.run_id: int = 0

    @classmethod
    def get_coordinator(cls) -> "TaskExecutionCoordinator":
        if cls._instance is None:
            cls._instance = TaskExecutionCoordinator()
        return cls._instance

    def begin_run(self) -> Tuple[int, asyncio.Event]:
        if self.active_task is not None and not self.active_task.done():
            self.active_task.cancel()
        self.run_id += 1
        self.is_running = True
        self.stop_requested = False
        self.active_task = None
        self.stop_event = asyncio.Event()
        return self.run_id, self.stop_event

    def attach_task(self, run_id: int, task: asyncio.Task):
        if self.run_id != run_id:
            return
        self.active_task = task
        if self.stop_requested and not task.done():
            task.cancel()

    async def request_stop(self, terminate_browser: bool = True) -> bool:
        """Immediately halt the running agent task, clear any verification wait, and close the browser session."""
        has_active_work = self.is_running or (self.active_task is not None and not self.active_task.done())
        HumanVerificationCoordinator.get_coordinator().reset()
        MissingInfoCoordinator.get_coordinator().reset()

        if not has_active_work:
            return False

        self.stop_requested = True
        if self.stop_event is not None:
            self.stop_event.set()

        task_ref = self.active_task
        if task_ref is not None and not task_ref.done():
            task_ref.cancel()
            try:
                await asyncio.wait([task_ref], timeout=2.0)
            except Exception:
                pass

        if terminate_browser:
            try:
                await asyncio.wait_for(BrowserSessionManager.obtain_manager().terminate_session(), timeout=5.0)
            except Exception:
                pass

        return True

    def finish_run(self, run_id: int):
        if self.run_id == run_id:
            self.is_running = False
            self.active_task = None
            self.stop_event = None

    def reset(self):
        if self.active_task is not None and not self.active_task.done():
            self.active_task.cancel()
        MissingInfoCoordinator.get_coordinator().reset()
        self.is_running = False
        self.stop_requested = False
        self.active_task = None
        self.stop_event = None


def build_verification_controller(
    include_document_tools: bool = False,
    expected_doc_id: Optional[str] = None,
    slot_key: str = "default",
) -> Controller:
    controller = Controller()
    resolved_slot = (slot_key or "default").strip() or "default"

    @controller.action(
        description=(
            "Pause execution for human verification ONLY when an actual human-only challenge blocks progress "
            "(anti-bot CAPTCHA, reCAPTCHA, hCaptcha, Cloudflare Turnstile, 2FA/phone prompt, OTP, or security block). "
            "Do NOT call this merely because a Google/SSO login popup opened in another tab — check list_tabs() first. "
            "Alerts the user in the frontend UI to complete the verification in their browser (Google Chrome, Microsoft Edge, or Brave)."
        )
    )
    async def pause_for_human_verification(reason: str = "CAPTCHA or security challenge detected") -> str:
        if (reason or "").strip().startswith("MISSING_DOC_INFO:") and AttachedDocumentStore.get_store().is_enabled(slot_key=resolved_slot):
            missing = reason.split(":", 1)[1].strip()
            return await MissingInfoCoordinator.get_coordinator().pause_for_missing_info(
                missing_fields=missing,
                slot_key=resolved_slot,
            )
        coordinator = HumanVerificationCoordinator.get_coordinator()
        return await coordinator.pause_for_verification(reason)

    if include_document_tools:
        @controller.action(
            description=(
                "Read the user's attached .txt or .md document to get exact details for answering website "
                "questions and filling forms. Only returns document content while Attached Document Mode is ON."
            )
        )
        async def read_attached_document() -> str:
            store = AttachedDocumentStore.get_store()
            if not store.is_enabled(slot_key=resolved_slot):
                return (
                    "Attached document mode is currently OFF. Do NOT use any attached document; "
                    "fill remaining fields normally based on the task message."
                )
            doc = store.get_active_document(expected_doc_id=expected_doc_id, slot_key=resolved_slot)
            if not doc:
                return "No attached document is currently loaded."
            return f"Attached file: {doc['filename']}\n\n{doc['content']}"

        @controller.action(
            description=(
                "Pause execution and warn the user in the frontend UI when the website asks a question or requires "
                "form information that is NOT present in the attached document (and not given in the task message). "
                "Do NOT invent or guess answers. First fill known fields, then call this tool with missing_fields."
            )
        )
        async def pause_for_missing_document_info(missing_fields: str = "", details: str = "") -> str:
            store = AttachedDocumentStore.get_store()
            if not store.is_enabled(slot_key=resolved_slot):
                return (
                    "Attached document mode is currently OFF; do not pause for missing document info and "
                    "proceed normally based on the task message."
                )
            return await MissingInfoCoordinator.get_coordinator().pause_for_missing_info(
                missing_fields=missing_fields,
                details=details,
                slot_key=resolved_slot,
            )

    return controller


SUPPORTED_BROWSER_SPECS: Dict[str, Dict[str, str]] = {
    "edge": {
        "id": "edge",
        "label": "Microsoft Edge",
        "short_label": "Edge",
        "inspect_url": "edge://inspect/#remote-debugging",
    },
    "chrome": {
        "id": "chrome",
        "label": "Google Chrome",
        "short_label": "Chrome",
        "inspect_url": "chrome://inspect/#remote-debugging",
    },
    "brave": {
        "id": "brave",
        "label": "Brave",
        "short_label": "Brave",
        "inspect_url": "brave://inspect/#remote-debugging",
    },
}

UNSUPPORTED_BROWSER_LABELS: Dict[str, str] = {
    "firefox": "Mozilla Firefox",
    "mozilla": "Mozilla Firefox",
    "safari": "Safari",
    "samsung": "Samsung Internet",
    "samsung_internet": "Samsung Internet",
    "samsungbrowser": "Samsung Internet",
    "opera": "Opera",
    "vivaldi": "Vivaldi",
    "mobile": "Mobile Browser",
    "unsupported": "this browser",
    "other": "this browser",
}

_LAST_INSPECT_OPEN_MAP: Dict[str, float] = {}


def _match_unsupported_browser_label(cleaned: str) -> Optional[str]:
    if not cleaned:
        return None
    for token, label in UNSUPPORTED_BROWSER_LABELS.items():
        if token in cleaned:
            return label
    return None


def resolve_browser_id(browser_hint: Optional[str]) -> Optional[str]:
    """Normalize a requested browser identifier to 'chrome', 'edge', 'brave', or None (auto-detect).

    Raises ValueError with user-friendly guidance if an unsupported browser (Firefox, Safari,
    Samsung Internet, Opera, etc.) is explicitly requested.
    """
    cleaned = (browser_hint or "").strip().lower()
    if not cleaned or cleaned in {"auto", "attached", "open", "open_browser", "isolated", "cloud"}:
        return None
    if any(tok in cleaned for tok in ("edge", "msedge")):
        return "edge"
    if any(tok in cleaned for tok in ("chrome", "chromium")):
        return "chrome"
    if "brave" in cleaned:
        return "brave"
    unsupported_label = _match_unsupported_browser_label(cleaned)
    if unsupported_label:
        raise ValueError(
            f"We currently do not allow {unsupported_label} for browser automation. "
            "Please switch to Google Chrome, Microsoft Edge, or Brave."
        )
    raise ValueError(
        f"Browser '{browser_hint}' is currently not supported. "
        "Please switch to Google Chrome, Microsoft Edge, or Brave."
    )


def get_browser_spec(browser_id: Optional[str]) -> Dict[str, str]:
    resolved = resolve_browser_id(browser_id) or "edge"
    return SUPPORTED_BROWSER_SPECS[resolved]


def _find_chrome_candidates() -> list[Path]:
    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base_dir = os.environ.get(env_var)
            if base_dir:
                for channel in ("Chrome", "Chrome Beta", "Chrome Dev", "Chrome SxS"):
                    candidates.append(Path(base_dir) / "Google" / channel / "Application" / "chrome.exe")
        for cmd_name in ("chrome", "google-chrome"):
            found = shutil.which(cmd_name)
            if found:
                candidates.append(Path(found))
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            Path("/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary"),
        ])
    else:
        for name in ("google-chrome-stable", "google-chrome", "google-chrome-beta", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    return candidates


def _find_edge_candidates() -> list[Path]:
    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_var in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
            base_dir = os.environ.get(env_var)
            if base_dir:
                candidates.append(Path(base_dir) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
        which_edge = shutil.which("msedge")
        if which_edge:
            candidates.append(Path(which_edge))
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path.home() / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ])
    else:
        for name in ("microsoft-edge-stable", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    return candidates


def _find_brave_candidates() -> list[Path]:
    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base_dir = os.environ.get(env_var)
            if base_dir:
                candidates.append(Path(base_dir) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe")
        for cmd_name in ("brave", "brave-browser"):
            found = shutil.which(cmd_name)
            if found:
                candidates.append(Path(found))
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            Path.home() / "Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        ])
    else:
        for name in ("brave-browser-stable", "brave-browser", "brave"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    return candidates


def find_browser_executable(browser_id: Optional[str] = None) -> str:
    """Locate an installed Chromium-family browser binary (Chrome, Edge, or Brave)."""
    resolved = resolve_browser_id(browser_id)
    order = [resolved] if resolved else ["edge", "chrome", "brave"]
    for fallback in ("edge", "chrome", "brave"):
        if fallback not in order:
            order.append(fallback)

    candidate_fn_map = {
        "edge": _find_edge_candidates,
        "chrome": _find_chrome_candidates,
        "brave": _find_brave_candidates,
    }
    for bid in order:
        for candidate in candidate_fn_map[bid]():
            if candidate.is_file():
                return str(candidate)

    raise RuntimeError(
        "No supported desktop browser (Google Chrome, Microsoft Edge, or Brave) was found on this machine. "
        "Please install Google Chrome, Microsoft Edge, or Brave."
    )


def list_installed_browsers() -> list[str]:
    """Return IDs of supported desktop browsers currently installed on this machine."""
    installed = []
    for bid, fn in (
        ("chrome", _find_chrome_candidates),
        ("edge", _find_edge_candidates),
        ("brave", _find_brave_candidates),
    ):
        if any(c.is_file() for c in fn()):
            installed.append(bid)
    return installed


@functools.lru_cache(maxsize=1)
def _find_edge_executable() -> str:
    """Locate the installed Microsoft Edge binary."""
    for candidate in _find_edge_candidates():
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError(
        "Microsoft Edge executable was not found. Please ensure Microsoft Edge, Google Chrome, or Brave is installed."
    )


_LOGGED_IN_SESSION_PATTERNS = (
    re.compile(r"\b(?:already|currently|existing)\s+(?:logged|signed)\s*-?\s*in\b", re.IGNORECASE),
    re.compile(r"\b(?:logged|signed)\s*-?\s*in\s+(?:account|session|profile|browser|tab|user|mail|email|gmail|site|app)\b", re.IGNORECASE),
    re.compile(r"\buse\s+(?:the\s+)?(?:already\s+)?(?:logged|signed)\s*-?\s*in\b", re.IGNORECASE),
    re.compile(r"\bfrom\s+(?:my|the)\s+(?:already\s+)?(?:logged|signed)\s*-?\s*in\b", re.IGNORECASE),
    re.compile(r"\buse\s+my\s+(?:existing\s+|current\s+)?(?:account|session|login|profile)\b", re.IGNORECASE),
    re.compile(r"\b(?:in|on|using|use)\s+(?:this|that|the\s+same|current|my|open)\s+(?:specific\s+)?(?:chrome|edge|brave|browser)\b", re.IGNORECASE),
    re.compile(r"\balready\s+(?:logged|signed)\b", re.IGNORECASE),
)


def task_requires_logged_in_session(task_text: Optional[str]) -> bool:
    """Return True when a task explicitly asks to use an existing logged-in browser session."""
    cleaned = (task_text or "").strip()
    if not cleaned:
        return False
    return any(pattern.search(cleaned) for pattern in _LOGGED_IN_SESSION_PATTERNS)


def normalize_browser_mode(browser_mode: Optional[str]) -> str:
    """Normalize requested browser session mode to 'attached', 'isolated', or 'cloud'."""
    cleaned = (browser_mode or "").strip().lower()
    if cleaned in {"", "isolated"}:
        return "isolated"
    if cleaned == "cloud":
        return "cloud"
    if cleaned in {"attached", "open", "open_browser", "auto"}:
        return "attached"
    resolved = resolve_browser_id(cleaned)
    if resolved in SUPPORTED_BROWSER_SPECS:
        return "attached"
    return "isolated"


def get_edge_user_data_dirs() -> list[Path]:
    """Locate Microsoft Edge user-data directories across platforms."""
    dirs = []
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            base = Path(local_app_data) / "Microsoft"
            for variant in ("Edge", "Edge Beta", "Edge Dev", "Edge SxS"):
                dirs.append(base / variant / "User Data")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Microsoft Edge"
        dirs.append(base)
    else:
        dirs.append(Path.home() / ".config" / "microsoft-edge")
        dirs.append(Path.home() / ".config" / "microsoft-edge-beta")
        dirs.append(Path.home() / ".config" / "microsoft-edge-dev")
    return dirs


def get_chrome_user_data_dirs() -> list[Path]:
    """Locate Google Chrome user-data directories across platforms."""
    dirs = []
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            base = Path(local_app_data) / "Google"
            for variant in ("Chrome", "Chrome Beta", "Chrome Dev", "Chrome SxS"):
                dirs.append(base / variant / "User Data")
            dirs.append(Path(local_app_data) / "Chromium" / "User Data")
    elif sys.platform == "darwin":
        app_support = Path.home() / "Library" / "Application Support" / "Google"
        dirs.append(app_support / "Chrome")
        dirs.append(app_support / "Chrome Canary")
    else:
        dirs.append(Path.home() / ".config" / "google-chrome")
        dirs.append(Path.home() / ".config" / "google-chrome-beta")
        dirs.append(Path.home() / ".config" / "chromium")
        dirs.append(Path.home() / ".config" / "chromium-browser")
        dirs.append(Path.home() / ".var" / "app" / "com.google.Chrome" / "config" / "google-chrome")
    return dirs


def get_brave_user_data_dirs() -> list[Path]:
    """Locate Brave user-data directories across platforms."""
    dirs = []
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            dirs.append(Path(local_app_data) / "BraveSoftware" / "Brave-Browser" / "User Data")
    elif sys.platform == "darwin":
        dirs.append(Path.home() / "Library" / "Application Support" / "BraveSoftware" / "Brave-Browser")
    else:
        dirs.append(Path.home() / ".config" / "BraveSoftware" / "Brave-Browser")
        dirs.append(Path.home() / ".var" / "app" / "com.brave.Browser" / "config" / "BraveSoftware" / "Brave-Browser")
    return dirs


def get_browser_user_data_dirs(browser_id: str) -> list[Path]:
    resolved = resolve_browser_id(browser_id) or "edge"
    if resolved == "edge":
        return get_edge_user_data_dirs()
    if resolved == "chrome":
        return get_chrome_user_data_dirs()
    return get_brave_user_data_dirs()


def _find_devtools_endpoint_in_dirs(dirs: list[Path]) -> Optional[Tuple[int, Optional[str], Path]]:
    """Find live Chromium DevTools endpoint (port, ws_path, user_data_dir) across candidate user-data dirs."""
    import socket

    for base in dirs:
        port_file = base / "DevToolsActivePort"
        if not port_file.is_file():
            continue
        try:
            lines = port_file.read_text(encoding="utf-8", errors="replace").splitlines()
            port = int(lines[0].strip())
            ws_path = lines[1].strip() if len(lines) > 1 and lines[1].strip().startswith("/") else None
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                return port, ws_path, base
        except (OSError, ValueError, IndexError):
            continue
    return None


def find_edge_devtools_endpoint() -> Optional[Tuple[int, Optional[str], Path]]:
    """Find live Microsoft Edge DevTools endpoint (port, ws_path, user_data_dir) if remote debugging is active."""
    return _find_devtools_endpoint_in_dirs(get_edge_user_data_dirs())


def find_browser_devtools_endpoint(browser_id: Optional[str] = None) -> Optional[Tuple[int, Optional[str], Path, str]]:
    """Find live DevTools endpoint for a specific browser ('chrome'|'edge'|'brave') or any supported browser."""
    resolved = resolve_browser_id(browser_id)
    if resolved == "edge":
        ep = find_edge_devtools_endpoint()
        return (ep[0], ep[1], ep[2], "edge") if ep is not None else None
    if resolved in {"chrome", "brave"}:
        ep = _find_devtools_endpoint_in_dirs(get_browser_user_data_dirs(resolved))
        return (ep[0], ep[1], ep[2], resolved) if ep is not None else None

    edge_ep = find_edge_devtools_endpoint()
    if edge_ep is not None:
        return edge_ep[0], edge_ep[1], edge_ep[2], "edge"
    for candidate in ("chrome", "brave"):
        ep = _find_devtools_endpoint_in_dirs(get_browser_user_data_dirs(candidate))
        if ep is not None:
            return ep[0], ep[1], ep[2], candidate
    return None


def find_edge_devtools_port() -> Optional[int]:
    """Find the live DevTools port for Microsoft Edge if remote debugging is active."""
    endpoint = find_edge_devtools_endpoint()
    return endpoint[0] if endpoint is not None else None


def find_browser_devtools_port(browser_id: Optional[str] = None) -> Optional[int]:
    """Find the live DevTools port for the requested (or any supported) browser."""
    if browser_id is None or resolve_browser_id(browser_id) == "edge":
        edge_port = find_edge_devtools_port()
        if edge_port is not None or (browser_id is not None and resolve_browser_id(browser_id) == "edge"):
            return edge_port
    ep = find_browser_devtools_endpoint(browser_id)
    return ep[0] if ep is not None else None


def resolve_edge_cdp_url(port: int, endpoint: Optional[Tuple[int, Optional[str], Path]] = None) -> str:
    """Resolve the WebSocket CDP URL for Edge (modern Edge disables /json/version HTTP discovery on default dir)."""
    if endpoint is None:
        endpoint = find_edge_devtools_endpoint()
    if endpoint is not None and endpoint[0] == port and endpoint[1]:
        return f"ws://127.0.0.1:{port}{endpoint[1]}"
    return f"http://127.0.0.1:{port}"


def resolve_browser_cdp_url(
    port: int,
    browser_id: Optional[str] = None,
    endpoint: Optional[Tuple[int, Optional[str], Path, str]] = None,
) -> str:
    """Resolve the WebSocket CDP URL for Chrome, Edge, or Brave."""
    if browser_id == "edge" and endpoint is None:
        return resolve_edge_cdp_url(port)
    if endpoint is None:
        endpoint = find_browser_devtools_endpoint(browser_id)
    if endpoint is not None and endpoint[0] == port and endpoint[1]:
        return f"ws://127.0.0.1:{port}{endpoint[1]}"
    return f"http://127.0.0.1:{port}"


def _read_edge_local_state(base: Path) -> Dict[str, Any]:
    """Read browser Local State JSON safely."""
    try:
        return json.loads((base / "Local State").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, TypeError):
        return {}


def get_browser_last_used_profile(browser_id: str = "edge") -> Optional[str]:
    """Return the last active profile directory name (e.g. 'Default' or 'Profile 1') for a browser."""
    for base in get_browser_user_data_dirs(browser_id):
        if not base.exists():
            continue
        state = _read_edge_local_state(base)
        last = (state.get("profile") or {}).get("last_used")
        if isinstance(last, str) and (base / last).is_dir():
            return last
        if (base / "Default").is_dir():
            return "Default"
    return None


def get_edge_last_used_profile() -> Optional[str]:
    """Return the last active profile directory name (e.g. 'Default' or 'Profile 1') for Microsoft Edge."""
    return get_browser_last_used_profile("edge")


def has_browser_remote_debugging_toggle(browser_id: str = "edge") -> Optional[bool]:
    """Check whether Local State records remote debugging user-enabled as True or False."""
    seen: Optional[bool] = None
    for base in get_browser_user_data_dirs(browser_id):
        if not base.exists():
            continue
        state = _read_edge_local_state(base)
        enabled = ((state.get("devtools") or {}).get("remote_debugging") or {}).get("user-enabled")
        if enabled is True:
            return True
        if enabled is False:
            seen = False
    return seen


def has_edge_remote_debugging_toggle() -> Optional[bool]:
    """Check whether Edge Local State records remote debugging user-enabled as True or False."""
    return has_browser_remote_debugging_toggle("edge")


def _win32_is_process_running(exe_name: str) -> Optional[bool]:
    """Fast (~12ms) Win32 EnumProcesses check avoiding heavy subprocess tasklist spawns."""
    try:
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        pids = (ctypes.c_ulong * 4096)()
        bytes_needed = ctypes.c_ulong()
        if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(bytes_needed)):
            return None
        count = min(4096, bytes_needed.value // ctypes.sizeof(ctypes.c_ulong))
        target = exe_name.lower()
        buf = ctypes.create_unicode_buffer(512)
        # PROCESS_QUERY_LIMITED_INFORMATION (0x1000) works across normal and elevated processes.
        for pid in pids[:count]:
            if not pid:
                continue
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if handle:
                try:
                    size = ctypes.c_ulong(512)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        if buf.value.rsplit("\\", 1)[-1].lower() == target:
                            return True
                finally:
                    kernel32.CloseHandle(handle)
        return False
    except Exception:
        return None


def is_browser_running(browser_id: str = "edge") -> bool:
    """Best-effort check whether Chrome, Edge, or Brave is currently running."""
    resolved = resolve_browser_id(browser_id) or "edge"
    win_img = {"edge": "msedge.exe", "chrome": "chrome.exe", "brave": "brave.exe"}[resolved]
    mac_proc = {"edge": "Microsoft Edge", "chrome": "Google Chrome", "brave": "Brave Browser"}[resolved]
    linux_proc = {"edge": "microsoft-edge", "chrome": "chrome", "brave": "brave"}[resolved]
    try:
        if sys.platform == "win32":
            fast_hit = _win32_is_process_running(win_img)
            if fast_hit is True:
                return True
            if fast_hit is False:
                return False
            out = subprocess.check_output(
                ["tasklist", "/FI", f"IMAGENAME eq {win_img}"],
                text=True,
                errors="replace",
                timeout=5,
            )
            return win_img in out.lower()
        elif sys.platform == "darwin":
            proc = subprocess.run(
                ["pgrep", "-f", mac_proc],
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
        else:
            proc = subprocess.run(
                ["pgrep", "-f", linux_proc],
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
    except Exception:
        return False


def is_edge_running() -> bool:
    """Best-effort check whether Microsoft Edge is currently running."""
    return is_browser_running("edge")


def launch_user_browser(browser_id: str = "edge", target_url: Optional[str] = None) -> bool:
    """Launch or open a tab in the user's real browser (Chrome, Edge, or Brave; never a temp isolated profile)."""
    resolved = resolve_browser_id(browser_id) or "edge"
    if resolved == "edge":
        return launch_user_edge(target_url) if target_url is not None else launch_user_edge()
    executable = find_browser_executable(resolved)
    cmd = [executable]
    profile_dir = get_browser_last_used_profile(resolved)
    if profile_dir:
        cmd.append(f"--profile-directory={profile_dir}")
    if target_url:
        cmd.append(target_url)

    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    return True


def launch_user_edge(target_url: Optional[str] = None) -> bool:
    """Launch or open a tab in the user's real laptop Microsoft Edge (never a temp isolated profile)."""
    edge_executable = _find_edge_executable()
    cmd = [edge_executable]
    profile_dir = get_edge_last_used_profile()
    if profile_dir:
        cmd.append(f"--profile-directory={profile_dir}")
    if target_url:
        cmd.append(target_url)

    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    return True


def open_browser_inspect_page(browser_id: str = "edge", force: bool = False) -> bool:
    """Open <scheme>://inspect/#remote-debugging in the user's Chrome, Edge, or Brave browser."""
    resolved = resolve_browser_id(browser_id) or "edge"
    if resolved == "edge":
        return open_edge_inspect_page(force=force)
    now = time.monotonic()
    last_ts = _LAST_INSPECT_OPEN_MAP.get(resolved, 0.0)
    if not force and (now - last_ts) < _INSPECT_OPEN_COOLDOWN_S:
        return False
    inspect_url = SUPPORTED_BROWSER_SPECS[resolved]["inspect_url"]
    launched = launch_user_browser(resolved, inspect_url)
    if launched:
        _LAST_INSPECT_OPEN_MAP[resolved] = now
    return launched


def open_edge_inspect_page(force: bool = False) -> bool:
    """Open edge://inspect/#remote-debugging in the user's laptop Microsoft Edge."""
    global _LAST_INSPECT_OPEN_TS
    now = time.monotonic()
    if not force and (now - _LAST_INSPECT_OPEN_TS) < _INSPECT_OPEN_COOLDOWN_S:
        return False
    launched = launch_user_edge("edge://inspect/#remote-debugging")
    if launched:
        _LAST_INSPECT_OPEN_TS = now
    return launched


async def ensure_browser_debugging_ready(
    browser_id: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    stop_event: Optional[asyncio.Event] = None,
    wait_timeout: float = 10.0,
) -> Tuple[str, int]:
    """Ensure the requested (or any supported) Chromium browser has remote debugging active."""
    resolved = resolve_browser_id(browser_id)
    if resolved == "edge":
        port = await ensure_edge_debugging_ready(on_status=on_status, stop_event=stop_event, wait_timeout=wait_timeout)
        return "edge", port

    if resolved is None:
        edge_port = find_edge_devtools_port()
        if edge_port is not None:
            return "edge", edge_port
        ep = find_browser_devtools_endpoint(None)
        if ep is not None:
            return ep[3], ep[0]
        for candidate in ("chrome", "edge", "brave"):
            if has_browser_remote_debugging_toggle(candidate) is True and not is_browser_running(candidate):
                resolved = candidate
                break
        if resolved is None:
            port = await ensure_edge_debugging_ready(on_status=on_status, stop_event=stop_event, wait_timeout=wait_timeout)
            return "edge", port

    spec = SUPPORTED_BROWSER_SPECS[resolved]
    existing_port = find_browser_devtools_port(resolved)
    if existing_port is not None:
        return resolved, existing_port

    def _emit(msg: str):
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    async def _poll_for_port(timeout_s: float) -> Optional[int]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise asyncio.CancelledError()
            found = find_browser_devtools_port(resolved)
            if found is not None:
                return found
            await asyncio.sleep(0.35)
        return find_browser_devtools_port(resolved)

    if stop_event is not None and stop_event.is_set():
        raise asyncio.CancelledError()

    if not is_browser_running(resolved):
        _emit(f"Launching your {spec['label']} browser...")
        await asyncio.to_thread(launch_user_browser, resolved)
        if has_browser_remote_debugging_toggle(resolved) is True:
            boot_port = await _poll_for_port(wait_timeout)
            if boot_port is not None:
                return resolved, boot_port

    raise RuntimeError(
        f"remote-debugging-setup: DevToolsActivePort not found for {spec['label']}. "
        f"Open {spec['inspect_url']} in {spec['label']} and tick "
        "'Allow remote debugging for this browser instance'."
    )


async def ensure_edge_debugging_ready(
    on_status: Optional[Callable[[str], None]] = None,
    stop_event: Optional[asyncio.Event] = None,
    wait_timeout: float = 10.0,
) -> int:
    """Ensure Microsoft Edge is running with remote debugging active and return its DevTools port."""
    existing_port = find_edge_devtools_port()
    if existing_port is not None:
        return existing_port

    def _emit(msg: str):
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    async def _poll_for_port(timeout_s: float) -> Optional[int]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise asyncio.CancelledError()
            found = find_edge_devtools_port()
            if found is not None:
                return found
            await asyncio.sleep(0.35)
        return find_edge_devtools_port()

    if stop_event is not None and stop_event.is_set():
        raise asyncio.CancelledError()

    if not is_edge_running():
        _emit("Launching your laptop Microsoft Edge browser...")
        await asyncio.to_thread(launch_user_edge)
        if has_edge_remote_debugging_toggle() is True:
            boot_port = await _poll_for_port(wait_timeout)
            if boot_port is not None:
                return boot_port

    raise RuntimeError(
        "remote-debugging-setup: DevToolsActivePort not found for Microsoft Edge. "
        "Open edge://inspect/#remote-debugging in Microsoft Edge and tick "
        "'Allow remote debugging for this browser instance'."
    )


def detect_open_browser_debugging(target_browser: Optional[str] = None) -> Dict[str, Any]:
    """Check whether the requested browser (or Chrome/Edge/Brave) currently has remote debugging enabled."""
    is_serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
    cloud_browser_available = bool(ConfigRegistry.lookup_secret("BROWSER_USE_API_KEY"))

    if target_browser:
        try:
            resolved = resolve_browser_id(target_browser)
        except ValueError as unsupported_err:
            cleaned = (target_browser or "").strip().lower()
            friendly = _match_unsupported_browser_label(cleaned) or target_browser
            return {
                "ready": False,
                "supported": False,
                "browser": friendly,
                "browser_id": cleaned or "unsupported",
                "browsers": [],
                "inspect_url": None,
                "port": None,
                "dirs": [],
                "browser_running": False,
                "edge_running": False,
                "toggle_enabled": None,
                "ambiguous": False,
                "is_serverless": is_serverless,
                "cloud_browser_available": cloud_browser_available,
                "message": str(unsupported_err),
            }
    else:
        resolved = None

    try:
        if resolved is not None:
            spec = SUPPORTED_BROWSER_SPECS[resolved]
            live_port = find_browser_devtools_port(resolved)
            dirs = [str(d) for d in get_browser_user_data_dirs(resolved) if d.exists()]
            running = is_browser_running(resolved)
            toggle = has_browser_remote_debugging_toggle(resolved)
            return {
                "ready": live_port is not None,
                "supported": True,
                "browser": spec["label"],
                "browser_id": resolved,
                "browsers": [spec["label"]] if live_port is not None else [],
                "inspect_url": spec["inspect_url"],
                "port": live_port,
                "dirs": dirs,
                "browser_running": running,
                "edge_running": running if resolved == "edge" else is_edge_running(),
                "toggle_enabled": toggle,
                "ambiguous": False,
                "installed_browsers": list_installed_browsers(),
                "is_serverless": is_serverless,
                "cloud_browser_available": cloud_browser_available,
            }

        ready_labels: list[str] = []
        ready_ids: list[str] = []
        first_port: Optional[int] = None
        all_dirs: list[str] = []
        for bid in ("edge", "chrome", "brave"):
            ep = find_browser_devtools_endpoint(bid)
            all_dirs.extend(str(d) for d in get_browser_user_data_dirs(bid) if d.exists())
            if ep is not None:
                ready_ids.append(bid)
                ready_labels.append(SUPPORTED_BROWSER_SPECS[bid]["label"])
                if first_port is None:
                    first_port = ep[0]

        primary_id = ready_ids[0] if ready_ids else "edge"
        primary_spec = SUPPORTED_BROWSER_SPECS[primary_id]
        return {
            "ready": len(ready_labels) > 0,
            "supported": True,
            "browser": primary_spec["label"],
            "browser_id": primary_id,
            "browsers": ready_labels,
            "inspect_url": primary_spec["inspect_url"],
            "port": first_port,
            "dirs": all_dirs,
            "browser_running": is_browser_running(primary_id),
            "edge_running": is_edge_running(),
            "toggle_enabled": has_browser_remote_debugging_toggle(primary_id),
            "ambiguous": False,
            "installed_browsers": list_installed_browsers(),
            "is_serverless": is_serverless,
            "cloud_browser_available": cloud_browser_available,
        }
    except Exception as exc:
        return {
            "ready": False,
            "supported": True,
            "browser": "Microsoft Edge",
            "browser_id": "edge",
            "browsers": [],
            "inspect_url": "edge://inspect/#remote-debugging",
            "port": None,
            "dirs": [],
            "browser_running": False,
            "edge_running": False,
            "toggle_enabled": None,
            "ambiguous": False,
            "is_serverless": is_serverless,
            "cloud_browser_available": cloud_browser_available,
            "error": str(exc),
        }


def _infer_browser_spec_from_text(raw: str, target_browser: Optional[str] = None) -> Dict[str, str]:
    lower = (raw or "").lower()
    if "brave://inspect" in lower or "for brave" in lower or "in brave" in lower:
        return SUPPORTED_BROWSER_SPECS["brave"]
    if "chrome://inspect" in lower or "google chrome" in lower:
        return SUPPORTED_BROWSER_SPECS["chrome"]
    if "edge://inspect" in lower or "microsoft edge" in lower:
        return SUPPORTED_BROWSER_SPECS["edge"]
    if target_browser:
        try:
            return get_browser_spec(target_browser)
        except ValueError:
            pass
    return SUPPORTED_BROWSER_SPECS["edge"]


def format_browser_connection_guidance(error: Any, target_browser: Optional[str] = None) -> Optional[str]:
    """Translate browser attachment errors into simple, browser-specific step-by-step instructions."""
    raw = str(error or "")
    lower = raw.lower()
    if any(tok in lower for tok in ("browser use cloud", "api.browser-use.com", "cloud browser")):
        return None
    spec = _infer_browser_spec_from_text(raw, target_browser=target_browser)
    label = spec["label"]
    inspect_url = spec["inspect_url"]

    if any(
        token in lower
        for token in (
            "remote-debugging-setup",
            "devtoolsactiveport not found",
            "not live yet",
            "edge remote debugging is not enabled",
            "remote debugging is not enabled",
        )
    ):
        return (
            f"{label} needs a quick one-time permission before the agent can open a new tab:\n"
            f"1. Open a new tab in {label} (Ctrl+T on Windows, Cmd+T on Mac).\n"
            f"2. Paste  {inspect_url}  into the address bar and press Enter.\n"
            f"3. Tick 'Allow remote debugging for this browser instance'.\n"
            f"4. Come back here, press Enter (or click 'Run Task'), and click 'Allow' on {label}'s permission popup."
        )

    is_cdp_403 = ("http 403" in lower or "status 403" in lower) and any(
        hint in lower for hint in ("cdp", "ws://", "websocket", "devtools", "remote debugging", "handshake", "127.0.0.1")
    )
    if is_cdp_403 or any(
        token in lower
        for token in (
            "permission-blocked",
            "cdp ws handshake failed",
            "opening handshake",
        )
    ):
        return (
            f"{label} did not approve the remote debugging connection (the 'Allow remote debugging?' prompt was dismissed, denied, or timed out). "
            f"Run the task again and click 'Allow' when {label} asks."
        )

    if "edge-not-running" in lower or "no running microsoft edge" in lower or "chrome-not-running" in lower:
        return (
            f"No running {label} window with active remote debugging was found to attach to. "
            f"Open {label} normally, enable remote debugging at {inspect_url}, and run the task again."
        )

    return None


def _is_ui_tab_url(tab_url: str, ui_netloc: Optional[str] = None) -> bool:
    """Return True if a browser tab URL points to the Web Agent frontend itself."""
    if not tab_url:
        return False
    try:
        parsed = urlparse(tab_url)
    except ValueError:
        return False
    netloc = (parsed.netloc or "").lower()
    if not netloc:
        return False
    if ui_netloc and netloc == ui_netloc.lower():
        return True
    return netloc in {"127.0.0.1:5000", "localhost:5000"}


def _is_ui_or_inspect_tab_url(tab_url: str, ui_netloc: Optional[str] = None) -> bool:
    """Return True if a tab URL is the Web Agent UI itself or an internal inspect/devtools tab."""
    if _is_ui_tab_url(tab_url, ui_netloc=ui_netloc):
        return True
    lower = (tab_url or "").strip().lower()
    return lower.startswith(("devtools://", "edge://inspect", "chrome://inspect", "brave://inspect"))


async def ensure_attached_working_tab(
    browser_session: Any,
    ui_netloc: Optional[str] = None,
    always_new_tab: bool = False,
) -> None:
    """Ensure an attached browser session works in a dedicated visible new tab, never hijacking the UI tab."""
    if getattr(browser_session, "kind", None) != "cdp":
        return
    start_fn = getattr(browser_session, "start", None)
    daemon_name_fn = getattr(browser_session, "_daemon_name", None)
    if not callable(start_fn) or not callable(daemon_name_fn):
        return

    await start_fn()

    from browser_use.browser.browser import _daemon_cdp, _daemon_request

    daemon_name = daemon_name_fn()
    try:
        current = await asyncio.to_thread(_daemon_request, daemon_name, {"meta": "current_tab"}, 5.0)
    except Exception:
        current = {}

    current_id = current.get("targetId") if isinstance(current, dict) else None
    current_url = (current.get("url") or "") if isinstance(current, dict) else ""

    if not always_new_tab and current_id and not _is_ui_or_inspect_tab_url(current_url, ui_netloc=ui_netloc):
        try:
            await asyncio.to_thread(_daemon_cdp, daemon_name, "Target.activateTarget", None, targetId=current_id)
        except Exception:
            pass
        return

    created = await asyncio.to_thread(
        _daemon_cdp,
        daemon_name,
        "Target.createTarget",
        None,
        url="about:blank",
        background=False,
    )
    new_tid = created.get("targetId") if isinstance(created, dict) else None
    if not new_tid:
        return

    attached = await asyncio.to_thread(
        _daemon_cdp,
        daemon_name,
        "Target.attachToTarget",
        None,
        targetId=new_tid,
        flatten=True,
    )
    new_sid = attached.get("sessionId") if isinstance(attached, dict) else None
    if new_sid:
        await asyncio.to_thread(
            _daemon_request,
            daemon_name,
            {"meta": "set_session", "session_id": new_sid, "target_id": new_tid},
            5.0,
        )
        browser_session._agent_tab = new_tid
        try:
            await asyncio.to_thread(_daemon_cdp, daemon_name, "Target.activateTarget", None, targetId=new_tid)
        except Exception:
            pass


class BrowserSessionManager:
    _singleton_handle: Optional["BrowserSessionManager"] = None

    def __init__(self):
        self.active_session: Optional[Browser] = None
        self.active_mode: Optional[str] = None
        self.active_browser_id: Optional[str] = None
        self.preferred_browser: Optional[str] = None

    @classmethod
    def obtain_manager(cls) -> "BrowserSessionManager":
        if cls._singleton_handle is None:
            cls._singleton_handle = BrowserSessionManager()
        return cls._singleton_handle

    async def acquire_session(
        self,
        background_operation: bool,
        browser_mode: str = "isolated",
        target_browser: Optional[str] = None,
    ) -> Browser:
        configure_repl_helpers_env()
        configure_serverless_runtime_dirs()
        requested_hint = target_browser if target_browser is not None else self.preferred_browser
        resolved_browser = resolve_browser_id(requested_hint)
        if resolved_browser is None and browser_mode:
            with_mode = (browser_mode or "").strip().lower()
            if with_mode in SUPPORTED_BROWSER_SPECS:
                resolved_browser = with_mode
        normalized_mode = normalize_browser_mode(browser_mode)

        if normalized_mode == "cloud":
            target_kind = "cloud"
        elif normalized_mode == "attached":
            target_kind = "cdp"
        else:
            target_kind = "chromium"

        expected_cdp_url: Optional[str] = None
        active_bid: Optional[str] = resolved_browser
        if target_kind == "cdp":
            if resolved_browser in (None, "edge"):
                edge_port = find_edge_devtools_port()
                if edge_port is not None:
                    expected_cdp_url = resolve_edge_cdp_url(edge_port)
                    active_bid = "edge"
                elif resolved_browser == "edge":
                    raise RuntimeError(
                        "remote-debugging-setup: DevToolsActivePort not found for Microsoft Edge. "
                        "Please open Microsoft Edge, navigate to edge://inspect/#remote-debugging, "
                        "and tick 'Allow remote debugging for this browser instance'."
                    )

            if expected_cdp_url is None:
                endpoint = find_browser_devtools_endpoint(resolved_browser)
                if endpoint is None:
                    spec = get_browser_spec(resolved_browser)
                    raise RuntimeError(
                        f"remote-debugging-setup: DevToolsActivePort not found for {spec['label']}. "
                        f"Please open {spec['label']}, navigate to {spec['inspect_url']}, "
                        "and tick 'Allow remote debugging for this browser instance'."
                    )
                active_bid = endpoint[3]
                expected_cdp_url = resolve_browser_cdp_url(endpoint[0], active_bid, endpoint=endpoint)

        if self.active_session is not None:
            session_kind = getattr(self.active_session, "kind", None)
            session_headless = getattr(self.active_session, "headless", None)
            needs_replace = session_kind != target_kind or (
                target_kind == "chromium"
                and (
                    session_headless != background_operation
                    or (active_bid and self.active_browser_id and active_bid != self.active_browser_id)
                )
            )
            if not needs_replace and target_kind == "cdp":
                current_cdp_url = getattr(self.active_session, "cdp_url", None)
                if current_cdp_url != expected_cdp_url or (active_bid and self.active_browser_id and active_bid != self.active_browser_id):
                    needs_replace = True
                else:
                    daemon_name = getattr(self.active_session, "name", None)
                    if daemon_name:
                        try:
                            from browser_harness import admin
                            if not admin.daemon_alive(daemon_name):
                                needs_replace = True
                        except Exception:
                            needs_replace = True
            if needs_replace:
                try:
                    await self.active_session.stop()
                except Exception:
                    pass
                self.active_session = None
                self.active_mode = None
                self.active_browser_id = None

        if (
            self.active_session is None
            or getattr(self.active_session, "stopped", False)
            or (
                getattr(self.active_session, "_local", None)
                and self.active_session._local.proc
                and self.active_session._local.proc.poll() is not None
            )
        ):
            cloud_kwargs: Dict[str, Any] = {}
            if is_serverless_environment():
                raw_cloud_timeout = os.getenv("CLOUD_BROWSER_TIMEOUT", "").strip()
                try:
                    parsed_ct = int(float(raw_cloud_timeout)) if raw_cloud_timeout else 10
                except ValueError:
                    parsed_ct = 10
                cloud_kwargs["cloud_timeout"] = max(1, min(240, parsed_ct))

            if target_kind == "cloud":
                self.active_session = Browser(use_cloud=True, live_view=False, keep_alive=True, **cloud_kwargs)
            elif target_kind == "cdp":
                assert expected_cdp_url is not None
                self.active_session = Browser(cdp_url=expected_cdp_url, keep_alive=True)
            else:
                try:
                    browser_exe = (
                        find_browser_executable(resolved_browser)
                        if resolved_browser
                        else _find_edge_executable()
                    )
                except RuntimeError:
                    try:
                        browser_exe = find_browser_executable(None)
                    except RuntimeError:
                        if ConfigRegistry.lookup_secret("BROWSER_USE_API_KEY"):
                            self.active_session = Browser(use_cloud=True, live_view=False, keep_alive=True, **cloud_kwargs)
                            self.active_mode = "cloud"
                            self.active_browser_id = "cloud"
                            return self.active_session
                        raise
                browser_kwargs: Dict[str, Any] = {
                    "headless": background_operation,
                    "keep_alive": True,
                    "executable_path": browser_exe,
                }
                self.active_session = Browser("chromium", **browser_kwargs)
            self.active_mode = normalized_mode
            self.active_browser_id = active_bid

        return self.active_session

    async def terminate_session(self):
        session = self.active_session
        self.active_session = None
        self.active_mode = None
        self.active_browser_id = None
        if session is not None:
            try:
                await session.stop()
            except Exception:
                pass

    @staticmethod
    def extract_task_conclusion(execution_output: Any) -> Tuple[str, bool]:
        if execution_output is None:
            return "❌ **Automation Error:**\n\nExecution stopped unexpectedly without a result.", False

        extracted_summary = ""
        final_res = execution_output.final_result() if hasattr(execution_output, "final_result") else None
        status = getattr(execution_output, "status", "completed")
        fault_memo = getattr(execution_output, "error", "") or ""

        if final_res and str(final_res).strip():
            extracted_summary = str(final_res).strip()
        elif status != "error" or not fault_memo:
            if getattr(execution_output, "text", None) and str(execution_output.text).strip():
                extracted_summary = str(execution_output.text).strip()
            elif getattr(execution_output, "output", None) and str(execution_output.output).strip() != "None":
                extracted_summary = str(execution_output.output).strip()
            elif getattr(execution_output, "messages", None):
                tail_msg = last_text(execution_output.messages)
                if tail_msg and tail_msg.strip():
                    extracted_summary = tail_msg.strip()

        agent_success = getattr(execution_output, "success", None)
        has_errors_fn = getattr(execution_output, "has_errors", None)
        has_errors = bool(has_errors_fn()) if callable(has_errors_fn) else bool(has_errors_fn)
        step_count = getattr(execution_output, "steps", 0)
        is_valid_run = (
            status == "completed"
            and not has_errors
            and bool(extracted_summary)
            and (agent_success is not False)
        )

        if not extracted_summary:
            connection_guidance = format_browser_connection_guidance(fault_memo) if fault_memo else None
            diagnostic_details = analyze_provider_exception(fault_memo) if fault_memo else None
            if connection_guidance:
                extracted_summary = f"🔐 **Open-Browser Attachment Setup Needed**\n\n{connection_guidance}"
            elif diagnostic_details:
                extracted_summary = (
                    f"⚠️ **{diagnostic_details['provider_title']} Limit Reached ({diagnostic_details['category'].replace('_', ' ').title()})**\n\n"
                    f"Operation paused because {diagnostic_details['provider_title']} reached request boundaries."
                )
            elif "402" in str(fault_memo) or "quota" in str(fault_memo).lower() or "credits" in str(fault_memo).lower():
                extracted_summary = "⚠️ **Browser credits exhausted (402 Quota)**\nPlease provide a free alternative token in configuration."
            elif status == "error":
                extracted_summary = f"❌ **Automation Error:**\n\n{fault_memo or 'Execution stopped unexpectedly.'}"
            elif status == "timeout":
                extracted_summary = "⏱️ **Operation Timed Out**"
            elif status == "max_steps":
                extracted_summary = f"⚠️ **Step Limit Reached:** Completed {step_count} iterations without final yield."
            else:
                extracted_summary = f"Notice: Process finished in {step_count} steps without returning text."
            is_valid_run = False

        return extracted_summary, is_valid_run
