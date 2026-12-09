import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from starlette.testclient import TestClient

suite_directory = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if suite_directory not in sys.path:
    sys.path.insert(0, suite_directory)

from agent_core.document_context import AttachedDocumentStore
from agent_core.navigation_driver import (
    BrowserSessionManager,
    detect_open_browser_debugging,
    ensure_attached_working_tab,
    find_browser_devtools_endpoint,
    format_browser_connection_guidance,
    resolve_browser_cdp_url,
    resolve_browser_id,
)
from backend.gateway import build_server_app
from core_config.environment_loader import VaultManager, configure_serverless_runtime_dirs
from core_config.history_db import TaskHistoryDatabase
from core_config.supabase_store import SupabaseStore


class TestMultiBrowserAndDeployment(unittest.TestCase):
    def test_resolve_browser_id_supported_and_unsupported(self):
        self.assertEqual(resolve_browser_id("chrome"), "chrome")
        self.assertEqual(resolve_browser_id("Google Chrome"), "chrome")
        self.assertEqual(resolve_browser_id("edge"), "edge")
        self.assertEqual(resolve_browser_id("Microsoft Edge"), "edge")
        self.assertEqual(resolve_browser_id("brave"), "brave")
        self.assertIsNone(resolve_browser_id("auto"))
        self.assertIsNone(resolve_browser_id(None))

        for bad in ("firefox", "safari", "samsung", "samsung_internet", "opera", "vivaldi", "mobile"):
            with self.assertRaises(ValueError) as ctx:
                resolve_browser_id(bad)
            self.assertIn("Google Chrome, Microsoft Edge, or Brave", str(ctx.exception))

    def test_find_chrome_and_brave_devtools_endpoints(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            chrome_dir = Path(tmpdir) / "chrome"
            brave_dir = Path(tmpdir) / "brave"
            chrome_dir.mkdir()
            brave_dir.mkdir()
            (chrome_dir / "DevToolsActivePort").write_text("9555\n/devtools/browser/chrome-1\n", encoding="utf-8")
            (brave_dir / "DevToolsActivePort").write_text("9666\n/devtools/browser/brave-1\n", encoding="utf-8")

            fake_conn = MagicMock()
            fake_conn.__enter__.return_value = fake_conn
            fake_conn.__exit__.return_value = False

            with (
                patch("agent_core.navigation_driver.get_chrome_user_data_dirs", return_value=[chrome_dir]),
                patch("agent_core.navigation_driver.get_brave_user_data_dirs", return_value=[brave_dir]),
                patch("socket.create_connection", return_value=fake_conn),
            ):
                ep_chrome = find_browser_devtools_endpoint("chrome")
                self.assertEqual(ep_chrome, (9555, "/devtools/browser/chrome-1", chrome_dir, "chrome"))
                self.assertEqual(
                    resolve_browser_cdp_url(9555, "chrome", endpoint=ep_chrome),
                    "ws://127.0.0.1:9555/devtools/browser/chrome-1",
                )

                ep_brave = find_browser_devtools_endpoint("brave")
                self.assertEqual(ep_brave, (9666, "/devtools/browser/brave-1", brave_dir, "brave"))
                self.assertEqual(
                    resolve_browser_cdp_url(9666, "brave", endpoint=ep_brave),
                    "ws://127.0.0.1:9666/devtools/browser/brave-1",
                )

    def test_detect_open_browser_debugging_per_browser_and_unsupported(self):
        with (
            patch("agent_core.navigation_driver.find_browser_devtools_port", side_effect=lambda b=None: 9229 if b == "chrome" else None),
            patch("agent_core.navigation_driver.get_browser_user_data_dirs", return_value=[]),
            patch("agent_core.navigation_driver.is_browser_running", return_value=True),
            patch("agent_core.navigation_driver.has_browser_remote_debugging_toggle", return_value=True),
            patch("agent_core.navigation_driver.list_installed_browsers", return_value=["chrome", "edge"]),
        ):
            chrome_status = detect_open_browser_debugging("chrome")
            self.assertTrue(chrome_status["supported"])
            self.assertTrue(chrome_status["ready"])
            self.assertEqual(chrome_status["browser"], "Google Chrome")
            self.assertEqual(chrome_status["inspect_url"], "chrome://inspect/#remote-debugging")

            brave_status = detect_open_browser_debugging("brave")
            self.assertTrue(brave_status["supported"])
            self.assertFalse(brave_status["ready"])
            self.assertEqual(brave_status["browser"], "Brave")
            self.assertEqual(brave_status["inspect_url"], "brave://inspect/#remote-debugging")

        firefox_status = detect_open_browser_debugging("firefox")
        self.assertFalse(firefox_status["supported"])
        self.assertFalse(firefox_status["ready"])
        self.assertEqual(firefox_status["browser"], "Mozilla Firefox")
        self.assertIn("Google Chrome, Microsoft Edge, or Brave", firefox_status["message"])

    def test_format_browser_connection_guidance_chrome_and_brave(self):
        chrome_msg = format_browser_connection_guidance(
            "remote-debugging-setup: DevToolsActivePort not found for Google Chrome"
        )
        self.assertIn("chrome://inspect/#remote-debugging", chrome_msg)
        self.assertIn("Google Chrome", chrome_msg)

        brave_msg = format_browser_connection_guidance(
            "remote-debugging-setup: DevToolsActivePort not found for Brave"
        )
        self.assertIn("brave://inspect/#remote-debugging", brave_msg)
        self.assertIn("Brave", brave_msg)

    def test_always_new_tab_opens_fresh_tab_even_when_other_tab_active(self):
        async def _test():
            fake_browser = MagicMock()
            fake_browser.kind = "cdp"
            fake_browser.start = AsyncMock()
            fake_browser._daemon_name = MagicMock(return_value="bu-chrome")

            cdp_calls = []

            def _fake_request(name, req, timeout=30):
                if req.get("meta") == "current_tab":
                    return {"targetId": "existing-gmail-tab", "url": "https://mail.google.com/"}
                return {"session_id": "sid-new"}

            def _fake_cdp(name, method, session_id=None, **params):
                cdp_calls.append((method, params))
                if method == "Target.createTarget":
                    return {"targetId": "fresh-agent-tab"}
                if method == "Target.attachToTarget":
                    return {"sessionId": "sid-new"}
                return {}

            with (
                patch("browser_use.browser.browser._daemon_request", side_effect=_fake_request),
                patch("browser_use.browser.browser._daemon_cdp", side_effect=_fake_cdp),
            ):
                await ensure_attached_working_tab(
                    fake_browser,
                    ui_netloc="127.0.0.1:5000",
                    always_new_tab=True,
                )

            self.assertEqual(fake_browser._agent_tab, "fresh-agent-tab")
            self.assertEqual(cdp_calls[0], ("Target.createTarget", {"url": "about:blank", "background": False}))
            self.assertEqual(cdp_calls[2], ("Target.activateTarget", {"targetId": "fresh-agent-tab"}))

        asyncio.run(_test())

    def test_session_manager_switches_between_chrome_and_edge(self):
        async def _test():
            manager = BrowserSessionManager()
            with (
                patch("agent_core.navigation_driver.find_edge_devtools_port", return_value=9222),
                patch(
                    "agent_core.navigation_driver.find_browser_devtools_endpoint",
                    return_value=(9555, "/devtools/browser/ch1", Path("."), "chrome"),
                ),
            ):
                edge_sess = await manager.acquire_session(False, browser_mode="attached", target_browser="edge")
                self.assertEqual(manager.active_browser_id, "edge")
                edge_sess.stop = AsyncMock()

                chrome_sess = await manager.acquire_session(False, browser_mode="attached", target_browser="chrome")
                edge_sess.stop.assert_awaited_once()
                self.assertEqual(manager.active_browser_id, "chrome")
                self.assertEqual(chrome_sess.cdp_url, "ws://127.0.0.1:9555/devtools/browser/ch1")

        asyncio.run(_test())

    def test_cors_and_private_network_access_headers(self):
        client = TestClient(build_server_app())
        preflight = client.options(
            "/api/browser-status",
            headers={
                "Origin": "https://my-web-agent.vercel.app",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(preflight.status_code, 204)
        self.assertEqual(preflight.headers.get("access-control-allow-origin"), "*")
        self.assertEqual(preflight.headers.get("access-control-allow-private-network"), "true")

        health = client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.headers.get("access-control-allow-private-network"), "true")
        body = health.json()
        self.assertEqual(body["supported_browsers"], ["chrome", "edge", "brave"])

    def test_open_browser_inspect_endpoint(self):
        client = TestClient(build_server_app())
        with patch("backend.gateway.open_browser_inspect_page", return_value=True) as mock_open:
            resp = client.post("/api/open-browser-inspect", json={"browser": "chrome"})
            self.assertEqual(resp.status_code, 200)
            payload = resp.json()
            self.assertTrue(payload["success"])
            self.assertEqual(payload["browser"], "Google Chrome")
            self.assertEqual(payload["inspect_url"], "chrome://inspect/#remote-debugging")
            mock_open.assert_called_once_with("chrome", True)

        bad_resp = client.post("/api/open-browser-inspect", json={"browser": "safari"})
        self.assertEqual(bad_resp.status_code, 400)
        self.assertFalse(bad_resp.json()["success"])

    def test_vercel_serverless_guards_and_api_index_entrypoint(self):
        with patch.dict(os.environ, {"VERCEL": "1", "GROQ_API_KEY": "gsk_secret_do_not_leak"}, clear=False):
            client = TestClient(build_server_app())

            keys_resp = client.get("/api/keys")
            self.assertEqual(keys_resp.status_code, 200)
            keys_data = keys_resp.json()
            self.assertTrue(keys_data["serverless"])
            self.assertEqual(keys_data["groq"], "")
            self.assertTrue(keys_data["configured"]["groq"])

            ok, label, msg = VaultManager.set_provider_secret("openai", "sk-session-only")
            self.assertTrue(ok)
            self.assertEqual(label, "OpenAI")
            self.assertIn("session", msg.lower())

            sse_resp = client.get("/api/run?task=Open+Gmail&browser_mode=attached&browser=chrome")
            self.assertEqual(sse_resp.status_code, 200)
            self.assertIn("Vercel cloud", sse_resp.text)

        # Verify api/index.py exports a working ASGI app without leaking VERCEL=1 to later tests
        had_vercel = "VERCEL" in os.environ
        prev_vercel = os.environ.get("VERCEL")
        try:
            from api.index import app as vercel_app
            vercel_client = TestClient(vercel_app)
            root_resp = vercel_client.get("/")
            self.assertEqual(root_resp.status_code, 200)
            self.assertIn("<title>Web Agent", root_resp.text)
        finally:
            if had_vercel and prev_vercel is not None:
                os.environ["VERCEL"] = prev_vercel
            else:
                os.environ.pop("VERCEL", None)

    def test_supabase_store_and_history_delegation(self):
        captured_calls = []

        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload
                self.content = json.dumps(payload).encode("utf-8") if payload is not None else b""

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeHttpxClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def request(self, method, url, params=None, json=None, headers=None):
                captured_calls.append((method, url, params, json))
                if method == "GET" and url.endswith("/task_history"):
                    if params and "offset" in params:
                        return FakeResponse([{"id": 1}])
                    return FakeResponse([{"id": 12, "task": "Check news", "succeeded": True, "created_at": "2026-12-01"}])
                if method == "GET" and url.endswith("/attached_documents"):
                    return FakeResponse([{
                        "slot_key": "default",
                        "doc_id": "doc_supa",
                        "filename": "profile.txt",
                        "content": "name: Demo",
                        "size_bytes": 10,
                        "line_count": 1,
                        "field_count": 1,
                        "use_document": True,
                    }])
                return FakeResponse([])

        with (
            patch.dict(os.environ, {"SUPABASE_URL": "https://demo.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "sb-secret"}),
            patch("core_config.supabase_store.httpx.Client", FakeHttpxClient),
        ):
            self.assertTrue(SupabaseStore.is_configured())
            TaskHistoryDatabase.record_task("Check news", True)
            tasks = TaskHistoryDatabase.get_recent_tasks(limit=10)
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["task"], "Check news")
            self.assertTrue(any(c[0] == "POST" and c[1].endswith("/task_history") for c in captured_calls))
            self.assertTrue(any(c[0] == "DELETE" and c[1].endswith("/task_history") for c in captured_calls))

            store = AttachedDocumentStore()
            status = store.get_status()
            self.assertTrue(status["has_document"])
            self.assertEqual(status["filename"], "profile.txt")
            self.assertTrue(status["use_document"])

    def test_serverless_runtime_dirs_and_supabase_key_headers(self):
        with patch.dict(os.environ, {"VERCEL": "1"}, clear=False):
            bh_home = configure_serverless_runtime_dirs()
            self.assertIsNotNone(bh_home)
            self.assertTrue(bh_home.exists())
            self.assertEqual(os.environ.get("BH_HOME"), str(bh_home))

            from browser_harness import paths as bh_paths
            self.assertEqual(bh_paths.home_dir(), bh_home.resolve())
            self.assertTrue(bh_paths.config_dir().exists())
            self.assertTrue(bh_paths.runtime_dir().exists())
            self.assertTrue(bh_paths.tmp_dir().exists())
            self.assertIn(str(Path(suite_directory).resolve()), os.environ.get("PYTHONPATH", ""))

        sent_headers = []

        class HeaderCaptureResponse:
            content = b"[]"
            def raise_for_status(self):
                return None
            def json(self):
                return []

        class HeaderCaptureClient:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def request(self, method, url, params=None, json=None, headers=None):
                sent_headers.append(dict(headers or {}))
                return HeaderCaptureResponse()

        with (
            patch.dict(os.environ, {"SUPABASE_URL": "https://demo.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "sb_secret_abc123"}),
            patch("core_config.supabase_store.httpx.Client", HeaderCaptureClient),
        ):
            SupabaseStore.get_recent_tasks(limit=5)

        with (
            patch.dict(os.environ, {"SUPABASE_URL": "https://demo.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "eyJhbGciOiJIUzI1NiJ9.payload.sig"}),
            patch("core_config.supabase_store.httpx.Client", HeaderCaptureClient),
        ):
            SupabaseStore.get_recent_tasks(limit=5)

        self.assertEqual(sent_headers[0].get("apikey"), "sb_secret_abc123")
        self.assertNotIn("Authorization", sent_headers[0])
        self.assertEqual(sent_headers[1].get("apikey"), "eyJhbGciOiJIUzI1NiJ9.payload.sig")
        self.assertEqual(sent_headers[1].get("Authorization"), "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig")

    def test_frontend_browser_detection_wizard_and_enter_to_run(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js runtime not available")

        script_path = os.path.join(suite_directory, "frontend", "scripts", "orchestrator_ui.js")
        node_harness = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const source = fs.readFileSync(process.argv[1], 'utf8');

function createEl(id) {
    return {
        id, value: '', checked: id === 'useOpenBrowserCheckbox', disabled: false, dataset: {},
        textContent: '', innerHTML: '', className: '', title: '',
        style: { display: 'none' }, children: [], scrollTop: 0, scrollHeight: 0,
        listeners: {},
        appendChild(c) { this.children.push(c); },
        addEventListener(ev, fn) { this.listeners[ev] = fn; },
        focus() {},
        scrollIntoView() {},
    };
}

const elements = {};
for (const id of [
    'unsupportedBrowserBanner', 'unsupportedBrowserTitle', 'unsupportedBrowserMessage',
    'unsupportedBrowserModal', 'unsupportedModalTitle', 'unsupportedModalMessage', 'btnCopySiteForBrowser',
    'cloudPermissionsModal', 'permPopupBadge', 'permClipboardBadge', 'cloudPermsFeedbackBox', 'btnAllowCloudPerms',
    'navBrowserBadge', 'browserIdentityPill', 'browserIdentityDot', 'browserIdentityText',
    'composerBrowserHint', 'useOpenBrowserLabel', 'useOpenBrowserCheckbox', 'backgroundModeCheckbox',
    'openBrowserSetupNotice', 'openBrowserTitleText', 'openBrowserStatusBadge',
    'btnOpenLiveTab', 'btnOpenCloudPerms', 'btnRecheckBrowserStatus', 'cloudReadyNote',
    'btnCopyEdgeInspect', 'btnOpenBrowserInspect', 'openBrowserInstructions',
    'permissionWarningLead', 'permissionStepsList', 'inspectUrlCode',
    'taskDirectiveInputBox', 'startExecutionButton', 'stopExecutionButton',
    'liveTerminalCard', 'summaryDisplayCard', 'summaryContentContainer', 'summaryStatusHeading',
    'humanVerificationCard', 'logsDisplaySection', 'taskHistoryContainer', 'taskHistoryList',
    'chatQueryInputBox', 'activeModelPill', 'activeModelPillText', 'engineChainPill',
]) {
    elements[id] = createEl(id);
}

const streams = [];
class MockEventSource {
    constructor(url) { this.url = url; streams.push(this); }
    close() {}
}

let currentUA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36';
let currentBrave = false;
let domReadyCb = null;
const openedTabs = [];
const mockStorage = {};

const sandbox = {
    console, JSON, URL, encodeURIComponent, setTimeout, clearTimeout, Promise, Math, Date,
    AbortController: global.AbortController,
    alert(m) { throw new Error(m); },
    marked: { parse: (t) => t },
    EventSource: MockEventSource,
    localStorage: {
        getItem: (k) => (k in mockStorage ? mockStorage[k] : null),
        setItem: (k, v) => { mockStorage[k] = String(v); },
    },
    navigator: {
        get userAgent() { return currentUA; },
        brave: { isBrave: async () => currentBrave },
    },
    window: {
        location: { hostname: '127.0.0.1', protocol: 'http:', href: 'http://127.0.0.1:5000/' },
        open(url, target) {
            const tab = {
                closed: false,
                location: { href: url },
                focus() {},
                close() { this.closed = true; },
                document: { open() {}, write() {}, close() {} },
            };
            openedTabs.push({ url, target, tab });
            return tab;
        },
        addEventListener() {},
    },
    fetch: async (url) => {
        if (url.startsWith('/api/browser-status')) {
            return {
                ok: true,
                json: async () => ({
                    ready: false,
                    supported: true,
                    browser: 'Google Chrome',
                    inspect_url: 'chrome://inspect/#remote-debugging',
                }),
            };
        }
        return { ok: true, json: async () => ({ history: [] }) };
    },
    document: {
        getElementById: (id) => elements[id] || null,
        createElement: (tag) => createEl(tag),
        addEventListener: (ev, fn) => { if (ev === 'DOMContentLoaded') domReadyCb = fn; },
    },
};

vm.runInNewContext(source, sandbox);

(async () => {
    // 1. Browser UA detection matrix
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 Chrome/145.0.0.0 Safari/537.36').id, 'chrome');
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 Chrome/145.0.0.0 Safari/537.36 Edg/145.0.0.0').id, 'edge');
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 (Windows NT 10.0; rv:136.0) Gecko/20100101 Firefox/136.0').id, 'firefox');
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15').id, 'safari');
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 Chrome/145.0.0.0 Safari/537.36 OPR/112.0.0.0').supported, false);
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 Chrome/145.0.0.0 Safari/537.36 Vivaldi/6.9').supported, false);
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 Chrome/145.0.0.0 Safari/537.36 DuckDuckGo/7').supported, false);
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 Chrome/145.0.0.0 Whale/3.26 Safari/537.36').supported, false);
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/25.0 Chrome/121.0.0.0 Mobile Safari/537.36').id, 'samsung');
    assert.strictEqual(sandbox.detectClientBrowserSync('Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36').supported, false);

    // 2. Chrome UI shows step-by-step Chrome permission wizard & Enter key triggers task
    domReadyCb();
    await new Promise((r) => setTimeout(r, 20));
    assert.strictEqual(elements.unsupportedBrowserBanner.style.display, 'none');
    assert.strictEqual(elements.browserIdentityText.textContent, 'Google Chrome');
    assert.ok(elements.permissionStepsList.innerHTML.includes('chrome://inspect/#remote-debugging'));
    assert.ok(elements.openBrowserStatusBadge.textContent.includes('Google Chrome'));

    // Shift+Enter does NOT run task
    elements.taskDirectiveInputBox.value = 'Open Wikipedia';
    elements.taskDirectiveInputBox.listeners.keydown({ key: 'Enter', shiftKey: true, isComposing: false, preventDefault() {} });
    assert.strictEqual(streams.length, 0);

    // Plain Enter DOES run task and includes browser=chrome
    let prevented = false;
    elements.taskDirectiveInputBox.listeners.keydown({ key: 'Enter', shiftKey: false, isComposing: false, preventDefault() { prevented = true; } });
    assert.strictEqual(prevented, true);
    assert.strictEqual(streams.length, 1);
    assert.ok(streams[0].url.includes('browser=chrome'));
    sandbox.isTaskRunning = false;

    // 3. Brave async detection
    currentBrave = true;
    const braveInfo = await sandbox.detectClientBrowserAsync();
    assert.strictEqual(braveInfo.id, 'brave');
    assert.ok(elements.permissionStepsList.innerHTML.includes('brave://inspect/#remote-debugging'));
    currentBrave = false;

    // 4. Unsupported Firefox blocks browser workflow, displays banner AND popup modal
    currentUA = 'Mozilla/5.0 (Windows NT 10.0; rv:136.0) Gecko/20100101 Firefox/136.0';
    await sandbox.detectClientBrowserAsync();
    assert.strictEqual(elements.unsupportedBrowserBanner.style.display, 'flex');
    assert.strictEqual(elements.unsupportedBrowserModal.style.display, 'block');
    assert.strictEqual(elements.unsupportedModalTitle.textContent, 'Switch to Chrome, Edge, or Brave');
    assert.ok(elements.unsupportedBrowserMessage.innerHTML.includes('Mozilla Firefox'));
    assert.ok(elements.unsupportedModalMessage.innerHTML.includes('Mozilla Firefox'));
    assert.strictEqual(elements.startExecutionButton.disabled, true);
    sandbox.triggerBrowserWorkflow();
    assert.strictEqual(streams.length, 1);

    // 5. Remote Vercel hosting runs zero-setup Cloud Browser mode & opens chromeless Live Tab (ui=false) next to Web Agent
    currentUA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36';
    sandbox.window.location.hostname = 'web-agent-five.vercel.app';
    sandbox.window.location.protocol = 'https:';
    sandbox.window.location.href = 'https://web-agent-five.vercel.app/';
    sandbox.fetch = async (url) => {
        if (url.startsWith('/api/browser-status')) {
            return { ok: true, json: async () => ({ ready: false, supported: true, cloud_browser_available: true, is_serverless: true }) };
        }
        return { ok: true, json: async () => ({ history: [] }) };
    };
    await sandbox.detectClientBrowserAsync();
    assert.strictEqual(elements.unsupportedBrowserModal.style.display, 'none');
    await sandbox.refreshOpenBrowserStatus();
    sandbox.maybeShowFirstTimeCloudPermissions();
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'block');
    await sandbox.requestCloudBrowserPermissions();
    assert.strictEqual(elements.permPopupBadge.textContent, 'Allowed');
    assert.ok(elements.openBrowserStatusBadge.textContent.includes('Cloud Ready'));
    assert.strictEqual(elements.openBrowserInstructions.style.display, 'none');

    elements.taskDirectiveInputBox.value = 'Check weather';
    sandbox.triggerBrowserWorkflow();
    assert.strictEqual(streams.length, 2);
    assert.ok(streams[1].url.startsWith('/api/run?'));
    assert.ok(streams[1].url.includes('browser_mode=cloud'));
    assert.ok(streams[1].url.includes('run_token='));
    assert.ok(openedTabs.some((t) => t.target === 'web_agent_live_tab'));

    // Live view SSE event navigates the opened new tab to live_url with ui=false (no tab-inside-a-tab chrome)
    streams[1].onmessage({ data: JSON.stringify({ type: 'live_view', url: 'https://live.browser-use.com/#wss=https%3A%2F%2Fdemo', text: 'Live ready' }) });
    const liveTab = openedTabs.find((t) => t.target === 'web_agent_live_tab').tab;
    assert.strictEqual(liveTab.location.href, 'https://live.browser-use.com/?ui=false#wss=https%3A%2F%2Fdemo');
    assert.strictEqual(elements.btnOpenLiveTab.style.display, 'inline-flex');

    // Live view ended clears dead live URL and hides Open Live Tab button
    const tabsCountBeforeEnd = openedTabs.length;
    streams[1].onmessage({ data: JSON.stringify({ type: 'live_view_ended', text: 'Cloud browser session closed.' }) });
    assert.strictEqual(elements.btnOpenLiveTab.style.display, 'none');
    sandbox.focusOrOpenLiveTab();
    assert.strictEqual(openedTabs.length, tabsCountBeforeEnd);

    console.log('FRONTEND_MULTI_BROWSER_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node_bin, "-e", node_harness, script_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Frontend multi-browser verification failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("FRONTEND_MULTI_BROWSER_OK", proc.stdout)

    def test_prepaint_boot_script_blocks_only_unsupported_browsers(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not available")

        index_html = (Path(suite_directory) / "frontend" / "index.html").read_text(encoding="utf-8")
        import re
        match = re.search(r"<title>.*?</title>\s*<script>(.*?)</script>", index_html, flags=re.DOTALL)
        self.assertIsNotNone(match, "Pre-paint browser detection script missing in <head>")
        boot_script = match.group(1)

        node_check = r"""
const assert = require('assert');
const vm = require('vm');
const bootScript = process.argv[1];

function runBoot(ua, uad, maxTouchPoints = 0) {
    const classes = new Set();
    const ctx = {
        navigator: { userAgent: ua, userAgentData: uad, maxTouchPoints },
        document: {
            documentElement: {
                classList: {
                    add(c) { classes.add(c); },
                    remove(c) { classes.delete(c); },
                },
            },
        },
        Number, Boolean, String, Array,
    };
    vm.runInNewContext(bootScript, ctx);
    return classes.has('unsupported-browser-boot');
}

// Supported desktop browsers must NOT trigger unsupported-browser-boot popup
assert.strictEqual(runBoot('Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/145.0.0.0 Safari/537.36'), false);
assert.strictEqual(runBoot('Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/145.0.0.0 Safari/537.36 Edg/145.0.0.0'), false);
assert.strictEqual(runBoot('Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/145.0.0.0 Safari/537.36', { brands: [{ brand: 'Brave' }], mobile: false }), false);

// Unsupported desktop and mobile browsers MUST trigger unsupported-browser-boot immediately
assert.strictEqual(runBoot('Mozilla/5.0 (Windows NT 10.0; rv:136.0) Gecko/20100101 Firefox/136.0'), true);
assert.strictEqual(runBoot('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Version/17.0 Safari/605.1.15'), true);
assert.strictEqual(runBoot('Mozilla/5.0 Chrome/145.0.0.0 Safari/537.36 OPR/112.0.0.0'), true);
assert.strictEqual(runBoot('Mozilla/5.0 Chrome/145.0.0.0 Safari/537.36 Vivaldi/6.9'), true);
assert.strictEqual(runBoot('Mozilla/5.0 (Linux; Android 14) Chrome/145.0.0.0 Mobile Safari/537.36'), true);
assert.strictEqual(runBoot('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/145.0.0.0 Safari/537.36', null, 5), true);
console.log('BOOT_GATE_OK');
"""
        proc = subprocess.run([node_bin, "-e", node_check, boot_script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Pre-paint boot gate failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("BOOT_GATE_OK", proc.stdout)

    def test_remote_permission_gate_blocks_until_all_permissions_granted(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not available")

        script_path = os.path.join(suite_directory, "frontend", "scripts", "orchestrator_ui.js")
        node_script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const source = fs.readFileSync(process.argv[1], 'utf8');
const elements = {};
function makeEl(id) {
    return {
        id, value: '', checked: id === 'useOpenBrowserCheckbox', disabled: false, dataset: {},
        textContent: '', innerHTML: '', className: '', title: '',
        style: { display: (id.includes('Modal') ? 'none' : '') },
        children: [], scrollTop: 0, scrollHeight: 0,
        addEventListener() {}, appendChild(c) { this.children.push(c); },
        focus() {}, scrollIntoView() {}, classList: { add() {}, remove() {}, toggle() {} },
    };
}
[
    'taskDirectiveInputBox', 'startExecutionButton', 'stopExecutionButton',
    'liveTerminalCard', 'summaryDisplayCard', 'summaryContentContainer', 'summaryStatusHeading',
    'humanVerificationCard', 'missingInfoWarningCard', 'logsDisplaySection',
    'useOpenBrowserCheckbox', 'useOpenBrowserLabel', 'backgroundModeCheckbox',
    'openBrowserSetupNotice', 'openBrowserStatusBadge', 'openBrowserTitleText',
    'btnDownloadExtension', 'btnOpenLiveTab', 'btnOpenCloudPerms',
    'btnOpenBrowserInspect', 'btnCopyEdgeInspect', 'btnRecheckBrowserStatus',
    'cloudReadyNote', 'openBrowserInstructions', 'permissionStepsList',
    'cloudPermissionsModal', 'cloudPermsFeedbackBox', 'btnAllowCloudPerms',
    'modalExtensionCard', 'permExtBadge', 'btnModalDownloadExt', 'btnCopyModalExtUrl',
    'modalExtInstallSteps', 'modalExtPageCode',
    'permPopupBadge', 'permClipboardBadge',
    'unsupportedBrowserBanner', 'unsupportedBrowserModal', 'toastContainer',
    'navBrowserBadge', 'browserIdentityPill', 'browserIdentityDot', 'browserIdentityText',
    'activeModelPill', 'activeModelPillText', 'liveActiveModelBadge', 'engineChainPill',
    'taskHistoryContainer', 'taskHistoryList', 'authHeaderArea', 'btnOpenAuthModal', 'authUserPill',
    'documentAuthLockBox', 'documentDropZone', 'useAttachedDocToggle',
].forEach((id) => { elements[id] = makeEl(id); });

const streams = [];
const postedMessages = [];
const windowListeners = {};
const mockStorage = {};
let popupShouldAllow = false;

class MockEventSource {
    constructor(url) { this.url = url; streams.push(this); }
    close() {}
}

const winObj = {
    location: { hostname: 'web-agent-five.vercel.app', origin: 'https://web-agent-five.vercel.app', protocol: 'https:', href: 'https://web-agent-five.vercel.app/' },
    addEventListener(evt, fn) {
        if (!windowListeners[evt]) windowListeners[evt] = [];
        windowListeners[evt].push(fn);
    },
    postMessage(data) { postedMessages.push(data); },
    open() {
        if (!popupShouldAllow) return null;
        return { closed: false, focus() {}, close() { this.closed = true; }, location: { href: '' }, document: { open() {}, write() {}, close() {} } };
    },
};

const sandbox = {
    console, JSON, URL, encodeURIComponent, setTimeout, clearTimeout, Promise, Math, Date,
    AbortController: global.AbortController,
    marked: { parse: (t) => t },
    EventSource: MockEventSource,
    localStorage: {
        getItem: (k) => (k in mockStorage ? mockStorage[k] : null),
        setItem: (k, v) => { mockStorage[k] = String(v); },
    },
    navigator: {
        userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/145.0.0.0 Safari/537.36',
        permissions: { query: async () => ({ state: 'granted' }) },
    },
    window: winObj,
    fetch: async (url) => {
        if (url.startsWith('/api/browser-status')) {
            return { ok: true, json: async () => ({ ready: false, supported: true, cloud_browser_available: true, is_serverless: true }) };
        }
        return { ok: true, json: async () => ({}) };
    },
    document: {
        getElementById: (id) => elements[id] || null,
        createElement: (t) => makeEl(t),
        addEventListener() {},
    },
};

vm.runInNewContext(source, sandbox);

(async () => {
    await sandbox.refreshOpenBrowserStatus();

    // 1. User enters task & clicks Run Task BEFORE granting permissions -> must NOT start, must open modal
    elements.taskDirectiveInputBox.value = 'Check latest AI news';
    sandbox.triggerBrowserWorkflow();
    assert.strictEqual(streams.length, 0);
    assert.ok(!postedMessages.some((m) => m.type === 'WEB_AGENT_EXT_START'));
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'block');
    assert.strictEqual(elements.cloudPermsFeedbackBox.style.display, 'block');
    assert.ok(elements.cloudPermsFeedbackBox.textContent.includes('Give all required permissions'));

    // 2. Dismissing modal with Continue does NOT run task; clicking Run Task again still blocks
    sandbox.closeCloudPermissionsModal(true);
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'none');
    assert.strictEqual(streams.length, 0);
    sandbox.triggerBrowserWorkflow();
    assert.strictEqual(streams.length, 0);
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'block');

    // 3. Granting Pop-ups auto-closes modal & runs the pending task cleanly!
    popupShouldAllow = true;
    await sandbox.requestCloudBrowserPermissions();
    assert.strictEqual(elements.permPopupBadge.textContent, 'Allowed');
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'none');
    assert.strictEqual(streams.length, 1);
    assert.ok(streams[0].url.includes('Check%20latest%20AI%20news'));

    // 5. Reset to no cloud browser fallback & no extension -> blocks until extension connects
    sandbox.isTaskRunning = false;
    vm.runInNewContext("cloudBrowserAvailable = false;", sandbox);
    sandbox.triggerBrowserWorkflow();
    assert.strictEqual(streams.length, 1);
    assert.ok(!postedMessages.some((m) => m.type === 'WEB_AGENT_EXT_START'));
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'block');
    assert.ok(elements.cloudPermsFeedbackBox.textContent.includes('Extension'));

    // Connecting extension auto-closes modal and runs the pending task via extension!
    (windowListeners.message || []).forEach((fn) => fn({
        source: winObj,
        origin: winObj.location.origin,
        data: { source: 'web-agent-extension', type: 'WEB_AGENT_EXT_PONG', version: '1.0.0' },
    }));
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'none');
    assert.ok(postedMessages.some((m) => m.type === 'WEB_AGENT_EXT_START' && m.payload.task === 'Check latest AI news'));

    console.log('PERMISSION_GATE_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node_bin, "-e", node_script, script_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Permission gate verification failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("PERMISSION_GATE_OK", proc.stdout)

    def test_serverless_cloud_live_view_and_control_signals(self):
        captured = []

        class FakeResponse:
            def __init__(self, payload):
                self._payload = payload
                self.content = json.dumps(payload).encode("utf-8") if payload is not None else b""

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        class FakeHttpxClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def request(self, method, url, params=None, json=None, headers=None):
                captured.append((method, url, params, json))
                if method == "GET" and params and "run_key" in params:
                    return FakeResponse([{"run_key": params["run_key"].replace("eq.", "")}])
                return FakeResponse([])

        with (
            patch.dict(os.environ, {"VERCEL": "1", "SUPABASE_URL": "https://demo.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "sb_secret"}),
            patch("core_config.supabase_store.httpx.Client", FakeHttpxClient),
        ):
            SupabaseStore.publish_control_signal("tok_abc", "stop")
            self.assertTrue(SupabaseStore.check_control_signal("tok_abc", "stop"))
            SupabaseStore.clear_control_signals("tok_abc")
            self.assertTrue(any(c[0] == "POST" and c[3]["run_key"] == "__ctrl__tok_abc__stop" for c in captured))
            self.assertTrue(any(c[0] == "DELETE" and "__ctrl__tok_abc__*" in str(c[2]) for c in captured))

            client = TestClient(build_server_app())
            resp = client.post("/api/stop", json={"run_token": "tok_abc"})
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["success"])

            resp_v = client.post("/api/resume-verification", json={"run_token": "tok_abc"})
            self.assertEqual(resp_v.status_code, 200)
            self.assertTrue(resp_v.json()["success"])

            resp_m = client.post("/api/continue-missing-info", json={"run_token": "tok_abc"})
            self.assertEqual(resp_m.status_code, 200)
            self.assertTrue(resp_m.json()["success"])

    def test_supabase_403_triggers_cooldown_without_spam(self):
        call_count = {"n": 0}

        class ForbiddenResponse:
            status_code = 403
            text = '{"message":"permission denied"}'
            content = b'{"message":"permission denied"}'

            def raise_for_status(self):
                raise RuntimeError("403 Forbidden")

        class ForbiddenClient:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def request(self, *args, **kwargs):
                call_count["n"] += 1
                return ForbiddenResponse()

        SupabaseStore._auth_blocked_until = 0.0
        SupabaseStore._auth_warned = False
        try:
            with (
                patch.dict(os.environ, {"SUPABASE_URL": "https://demo.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "sb_secret"}),
                patch("core_config.supabase_store.httpx.Client", ForbiddenClient),
            ):
                with self.assertRaises(RuntimeError):
                    SupabaseStore.get_recent_tasks(limit=5)
                self.assertFalse(SupabaseStore.is_available())
                with self.assertRaises(RuntimeError):
                    SupabaseStore.get_recent_tasks(limit=5)
                self.assertEqual(call_count["n"], 1)
        finally:
            SupabaseStore._auth_blocked_until = 0.0
            SupabaseStore._auth_warned = False

    def test_supabase_42501_fallback_and_control_endpoints_graceful_on_cooldown(self):
        call_count = {"n": 0}

        class PermissionDeniedResponse:
            status_code = 403
            text = '{"code":"42501","hint":"Grant the required privileges to the current role with: GRANT SELECT ON public.task_history TO service_role;","message":"permission denied for table task_history"}'
            content = text.encode("utf-8")

            def raise_for_status(self):
                raise RuntimeError("403 Forbidden")

        class PermissionDeniedClient:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def request(self, *args, **kwargs):
                call_count["n"] += 1
                return PermissionDeniedResponse()

        SupabaseStore._auth_blocked_until = 0.0
        SupabaseStore._auth_warned = False
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                fake_sqlite = Path(tmpdir) / "vercel_fallback.db"
                with (
                    patch.dict(os.environ, {"VERCEL": "1", "SUPABASE_URL": "https://demo.supabase.co", "SUPABASE_SERVICE_ROLE_KEY": "sb_secret"}),
                    patch("core_config.supabase_store.httpx.Client", PermissionDeniedClient),
                    patch.object(TaskHistoryDatabase, "_effective_sqlite_path", return_value=fake_sqlite),
                ):
                    with self.assertLogs("web_agent.supabase", level="WARNING") as supa_logs:
                        # First call triggers 403 -> cooldown and falls back to SQLite
                        TaskHistoryDatabase.record_task("Test fallback task", True)
                    self.assertTrue(any("deployment/supabase_schema.sql" in msg for msg in supa_logs.output))
                    self.assertFalse(SupabaseStore.is_available())
                    self.assertEqual(call_count["n"], 1)

                    # Subsequent TaskHistoryDatabase calls skip Supabase cleanly without hitting HTTP or logging warnings
                    TaskHistoryDatabase.save_handoff_snapshot("run_1", "Test", "gemini", "m1", [], [])
                    recent = TaskHistoryDatabase.get_recent_tasks(limit=5)
                    self.assertEqual(len(recent), 1)
                    self.assertEqual(recent[0]["task"], "Test fallback task")
                    self.assertEqual(call_count["n"], 1)

                    client = TestClient(build_server_app())
                    for endpoint in ("/api/stop", "/api/resume-verification", "/api/continue-missing-info"):
                        resp = client.post(endpoint, json={"run_token": "tok_cooldown"})
                        self.assertEqual(resp.status_code, 200)
                        self.assertFalse(resp.json()["success"])

                    health = client.get("/api/health")
                    self.assertEqual(health.status_code, 200)
                    self.assertTrue(health.json()["supabase_configured"])
                    self.assertFalse(health.json()["supabase_available"])

                    loading_page = client.get("/live-loading")
                    self.assertEqual(loading_page.status_code, 200)
                    self.assertIn("Launching Cloud Browser Tab", loading_page.text)
        finally:
            SupabaseStore._auth_blocked_until = 0.0
            SupabaseStore._auth_warned = False

    def test_cloud_403_does_not_trigger_local_edge_guidance_and_schema_has_grants(self):
        self.assertIsNone(
            format_browser_connection_guidance("Browser Use Cloud POST /browsers failed: HTTP 403 Forbidden")
        )
        schema_sql = (Path(suite_directory) / "deployment" / "supabase_schema.sql").read_text(encoding="utf-8")
        self.assertIn("GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;", schema_sql)
        self.assertIn("GRANT ALL PRIVILEGES ON TABLE public.task_history TO anon, authenticated, service_role;", schema_sql)
        self.assertIn("GRANT ALL PRIVILEGES ON TABLE public.attached_documents TO anon, authenticated, service_role;", schema_sql)

    def test_serverless_failover_caps_timeout_and_submodel_retries(self):
        from agent_core.provider_failover import construct_agent_llm

        with patch.dict(
            os.environ,
            {
                "VERCEL": "1",
                "GOOGLE_API_KEY": "AIzaSyFakeKeyForTest12345",
                "GROQ_API_KEY": "gsk_FakeKeyForTest12345",
                "AI_ENGINE_TIMEOUT": "28.0",
            },
            clear=False,
        ):
            bridge = construct_agent_llm(persist_history=False)
            self.assertIsNotNone(bridge)
            self.assertLessEqual(bridge.providers[0].timeout_s, 12.0)

    def test_logged_in_session_tasks_require_extension_on_cloud_and_attach_locally(self):
        from agent_core.navigation_driver import task_requires_logged_in_session

        self.assertTrue(task_requires_logged_in_session('go to gmail(just search) and use already logged in gmail send email'))
        self.assertTrue(task_requires_logged_in_session('open my already signed in github account and star repo'))
        self.assertTrue(task_requires_logged_in_session('check orders using my existing account in this browser'))
        self.assertFalse(task_requires_logged_in_session('Check latest AI news'))
        self.assertFalse(task_requires_logged_in_session('Go to amazon.com and find smartphones'))

        client = TestClient(build_server_app())
        cloud_resp = client.get(
            "/api/run?task=use+already+logged+in+github+to+star+repo&browser_mode=cloud&browser=edge"
        )
        self.assertEqual(cloud_resp.status_code, 200)
        self.assertIn("Extension", cloud_resp.text)
        self.assertIn("Cloud Browser", cloud_resp.text)

        # Locally, isolated mode upgrades to attached for logged-in session tasks so existing browser logins are used.
        with patch("backend.gateway.is_serverless_environment", return_value=False), \
             patch("backend.gateway.ensure_edge_debugging_ready", side_effect=RuntimeError("remote-debugging-setup: DevToolsActivePort not found for Microsoft Edge")):
            local_resp = client.get(
                "/api/run?task=use+already+logged+in+outlook+to+check+inbox&browser_mode=isolated&browser=edge"
            )
            self.assertEqual(local_resp.status_code, 200)
            self.assertIn("edge://inspect/#remote-debugging", local_resp.text)

    def test_frontend_requires_extension_for_logged_in_session_tasks_even_when_cloud_ready(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not available")

        script_path = os.path.join(suite_directory, "frontend", "scripts", "orchestrator_ui.js")
        node_script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const source = fs.readFileSync(process.argv[1], 'utf8');
const elements = {};
function makeEl(id) {
    return {
        id, value: '', checked: id === 'useOpenBrowserCheckbox', disabled: false, dataset: {},
        textContent: '', innerHTML: '', className: '', title: '',
        style: { display: (id.includes('Modal') ? 'none' : '') },
        children: [], scrollTop: 0, scrollHeight: 0,
        addEventListener() {}, appendChild(c) { this.children.push(c); },
        focus() {}, scrollIntoView() {}, classList: { add() {}, remove() {}, toggle() {} },
    };
}
[
    'taskDirectiveInputBox', 'startExecutionButton', 'stopExecutionButton',
    'liveTerminalCard', 'summaryDisplayCard', 'summaryContentContainer', 'summaryStatusHeading',
    'humanVerificationCard', 'missingInfoWarningCard', 'logsDisplaySection',
    'useOpenBrowserCheckbox', 'useOpenBrowserLabel', 'backgroundModeCheckbox',
    'openBrowserSetupNotice', 'openBrowserStatusBadge', 'openBrowserTitleText',
    'btnDownloadExtension', 'btnOpenLiveTab', 'btnOpenCloudPerms',
    'btnOpenBrowserInspect', 'btnCopyEdgeInspect', 'btnRecheckBrowserStatus',
    'cloudReadyNote', 'openBrowserInstructions', 'permissionStepsList',
    'cloudPermissionsModal', 'cloudPermsFeedbackBox', 'btnAllowCloudPerms',
    'modalExtensionCard', 'permExtBadge', 'btnModalDownloadExt', 'btnCopyModalExtUrl',
    'modalExtInstallSteps', 'modalExtPageCode',
    'permPopupBadge', 'permClipboardBadge',
    'unsupportedBrowserBanner', 'unsupportedBrowserModal', 'toastContainer',
    'navBrowserBadge', 'browserIdentityPill', 'browserIdentityDot', 'browserIdentityText',
    'activeModelPill', 'activeModelPillText', 'liveActiveModelBadge', 'engineChainPill',
    'taskHistoryContainer', 'taskHistoryList', 'authHeaderArea', 'btnOpenAuthModal', 'authUserPill',
    'documentAuthLockBox', 'documentDropZone', 'useAttachedDocToggle',
].forEach((id) => { elements[id] = makeEl(id); });

const streams = [];
const postedMessages = [];
const windowListeners = {};
const mockStorage = { web_agent_popup_granted: '1', web_agent_setup_ext_v1: '1' };

class MockEventSource {
    constructor(url) { this.url = url; streams.push(this); }
    close() {}
}

const winObj = {
    location: { hostname: 'web-agent-five.vercel.app', origin: 'https://web-agent-five.vercel.app', protocol: 'https:', href: 'https://web-agent-five.vercel.app/' },
    addEventListener(evt, fn) {
        if (!windowListeners[evt]) windowListeners[evt] = [];
        windowListeners[evt].push(fn);
    },
    postMessage(data) { postedMessages.push(data); },
    open() {
        return { closed: false, focus() {}, close() { this.closed = true; }, location: { href: '' }, document: { open() {}, write() {}, close() {} } };
    },
};

const sandbox = {
    console, JSON, URL, encodeURIComponent, setTimeout, clearTimeout, Promise, Math, Date,
    AbortController: global.AbortController,
    marked: { parse: (t) => t },
    EventSource: MockEventSource,
    localStorage: {
        getItem: (k) => (k in mockStorage ? mockStorage[k] : null),
        setItem: (k, v) => { mockStorage[k] = String(v); },
    },
    navigator: {
        userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/145.0.0.0 Safari/537.36 Edg/145.0.0.0',
        permissions: { query: async () => ({ state: 'granted' }) },
    },
    window: winObj,
    fetch: async () => ({ ok: true, json: async () => ({ ready: false, supported: true, cloud_browser_available: true, is_serverless: true }) }),
    document: {
        getElementById: (id) => elements[id] || null,
        createElement: (t) => makeEl(t),
        addEventListener() {},
    },
};

vm.runInNewContext(source, sandbox);

(async () => {
    await sandbox.refreshOpenBrowserStatus();

    // Even though popups & cloudBrowserAvailable are ready, a logged-in session task must NOT silently launch guest Cloud Browser.
    elements.taskDirectiveInputBox.value = 'go to gmail and use already logged in gmail send email to user@example.edu';
    sandbox.triggerBrowserWorkflow();
    assert.strictEqual(streams.length, 0);
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'block');
    assert.ok(elements.cloudPermsFeedbackBox.textContent.includes('Extension'));

    // Connecting the extension auto-runs the pending logged-in task inside the user's real browser tab.
    (windowListeners.message || []).forEach((fn) => fn({
        source: winObj,
        origin: winObj.location.origin,
        data: { source: 'web-agent-extension', type: 'WEB_AGENT_EXT_PONG', version: '1.0.0' },
    }));
    assert.strictEqual(elements.cloudPermissionsModal.style.display, 'none');
    assert.ok(postedMessages.some((m) => m.type === 'WEB_AGENT_EXT_START' && m.payload.task.includes('already logged in')));

    // Locally, when extension is not connected and Use Open Browser was unchecked, logged-in session tasks auto-enable attached mode.
    sandbox.isTaskRunning = false;
    vm.runInNewContext("extensionConnected = false;", sandbox);
    winObj.location.hostname = '127.0.0.1';
    winObj.location.origin = 'http://127.0.0.1:5000';
    winObj.location.protocol = 'http:';
    winObj.location.href = 'http://127.0.0.1:5000/';
    elements.useOpenBrowserCheckbox.checked = false;
    elements.taskDirectiveInputBox.value = 'open my already signed in github account';
    sandbox.triggerBrowserWorkflow();
    assert.strictEqual(elements.useOpenBrowserCheckbox.checked, true);
    assert.strictEqual(streams.length, 1);
    assert.ok(streams[0].url.includes('browser_mode=attached'));

    console.log('LOGGED_IN_SESSION_GUARD_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node_bin, "-e", node_script, script_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Frontend logged-in session guard failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("LOGGED_IN_SESSION_GUARD_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
