import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic_ai.messages import BinaryContent, ModelResponse, TextPart
from pydantic_ai.models import Model
from starlette.testclient import TestClient

from agent_core.document_context import AttachedDocumentStore
from agent_core.extension_planner import (
    _extract_balanced_json,
    _normalize_actions,
    plan_extension_step,
)
from agent_core.provider_failover import ProviderSlot, ResilientModelBridge
from backend.gateway import build_server_app
from core_config.history_db import TaskHistoryDatabase


PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXTENSION_DIR = PROJECT_ROOT / "extension"


class TestExtensionBundleAndManifest(unittest.TestCase):
    def test_manifest_and_required_assets_exist(self):
        manifest_path = EXTENSION_DIR / "manifest.json"
        self.assertTrue(manifest_path.is_file(), "extension/manifest.json missing")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertEqual(manifest.get("manifest_version"), 3)
        self.assertIn("tabs", manifest.get("permissions", []))
        self.assertIn("scripting", manifest.get("permissions", []))
        self.assertIn("debugger", manifest.get("permissions", []))
        self.assertIn("<all_urls>", manifest.get("host_permissions", []))
        self.assertEqual(manifest.get("background", {}).get("service_worker"), "background.js")
        self.assertEqual(manifest.get("action", {}).get("default_popup"), "popup.html")

        for rel in ("background.js", "content_script.js", "tab_inspector.js", "popup.html", "popup.js", "README.md"):
            self.assertTrue((EXTENSION_DIR / rel).is_file(), f"Missing extension/{rel}")

        index_html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btnModalDownloadExt"', index_html)
        self.assertIn('id="btnCopyModalExtUrl"', index_html)
        self.assertIn('href="/api/extension-bundle.zip"', index_html)
        self.assertIn('id="permExtBadge"', index_html)

        for size in ("16", "48", "128"):
            icon_rel = manifest["icons"][size]
            icon_path = EXTENSION_DIR / icon_rel
            self.assertTrue(icon_path.is_file(), f"Missing icon {icon_rel}")
            self.assertEqual(icon_path.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

        vercel_cfg = json.loads((PROJECT_ROOT / "vercel.json").read_text(encoding="utf-8"))
        include_files = vercel_cfg["functions"]["api/index.py"]["includeFiles"]
        self.assertIn("extension/**", include_files)

    def test_extension_zip_download_and_health_endpoint(self):
        client = TestClient(build_server_app())

        health = client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json().get("extension_available"))

        bundle_res = client.get("/api/extension-bundle.zip")
        self.assertEqual(bundle_res.status_code, 200)
        self.assertEqual(bundle_res.headers.get("content-type"), "application/zip")
        self.assertIn("web-agent-extension.zip", bundle_res.headers.get("content-disposition", ""))

        with zipfile.ZipFile(io.BytesIO(bundle_res.content), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("web-agent-extension/manifest.json", names)
            self.assertIn("web-agent-extension/background.js", names)
            self.assertIn("web-agent-extension/content_script.js", names)
            self.assertIn("web-agent-extension/tab_inspector.js", names)
            self.assertIn("web-agent-extension/popup.html", names)
            self.assertIn("web-agent-extension/icons/icon128.png", names)


class TestExtensionPlannerAndEndpoint(unittest.TestCase):
    def test_json_extraction_and_action_normalization(self):
        fenced = 'Here is the plan:\n```json\n{"thought": "Open site", "actions": [{"type": "navigate", "url": "https://example.com"}, {"type": "click", "element_id": "el_1"}]}\n```'
        parsed = _extract_balanced_json(fenced)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["thought"], "Open site")

        # Batch must stop right after navigate so caller re-observes the new page.
        norm = _normalize_actions(parsed["actions"])
        self.assertEqual(len(norm), 1)
        self.assertEqual(norm[0]["type"], "navigate")

        # Multi-field typing batch is preserved cleanly up to terminal action.
        batch = _normalize_actions([
            {"type": "type", "element_id": "in_1", "value": "Jane", "submit": False},
            {"type": "select", "element_id": "in_2", "value": "India"},
            {"type": "click", "element_id": "el_5", "text_hint": "Continue"},
        ])
        self.assertEqual([a["type"] for a in batch], ["type", "select", "click"])
        self.assertTrue(batch[0]["clear"])
        self.assertFalse(batch[0]["submit"])

    def test_step_endpoint_propagates_cooldowns_document_and_history(self):
        dummy_model = MagicMock(spec=Model)
        dummy_model.model_name = "gemini-3.5-flash"
        dummy_model.system = "google"
        bridge = ResilientModelBridge(
            providers=[
                ProviderSlot(provider_id="gemini", model=dummy_model, model_name="gemini-3.5-flash", label="Google Gemini"),
                ProviderSlot(provider_id="groq", model=dummy_model, model_name="llama-3.3-70b-versatile", label="Groq"),
            ],
        )

        captured_messages = []

        async def fake_request(message_sequence, tuning_params, call_parameters):
            captured_messages.append(message_sequence)
            # Confirm incoming gemini cooldown prevented clearing or overwriting it prematurely:
            self.assertGreater(bridge.providers[0].cooldown_until, time.monotonic() - 1.0)
            # Mark active tier as groq (index 1) cleanly:
            bridge._activate_slot(1, "llama-3.3-70b-versatile", dummy_model)
            return ModelResponse(
                parts=[
                    TextPart(
                        content=json.dumps({
                            "thought": "Search for smartphones on Amazon",
                            "actions": [
                                {
                                    "type": "type",
                                    "element_id": "in_1",
                                    "text_hint": "Search Amazon",
                                    "value": "smartphones",
                                    "clear": True,
                                    "submit": True,
                                }
                            ],
                        })
                    )
                ]
            )

        bridge.request = fake_request

        orig_db = TaskHistoryDatabase.DB_PATH
        with tempfile.TemporaryDirectory() as td:
            TaskHistoryDatabase.DB_PATH = Path(td) / "ext_step_test.db"
            AttachedDocumentStore.get_store().reset()
            try:
                client = TestClient(build_server_app())
                signup = client.post(
                    "/api/auth/signup",
                    json={"name": "Ext User", "email": "extuser1@gmail.com", "password": "Password123"},
                )
                self.assertEqual(signup.status_code, 201)

                with patch("agent_core.extension_planner.construct_agent_llm", return_value=bridge):
                    res = client.post(
                        "/api/extension/step",
                        json={
                            "task": "Search Amazon for smartphones",
                            "step": 1,
                            "max_steps": 15,
                            "observation": {
                                "url": "https://www.amazon.com/",
                                "title": "Amazon.com",
                                "inputs": [{"id": "in_1", "tag": "input", "type": "text", "label": "Search Amazon", "value": ""}],
                                "items": [],
                                "text_excerpt": "Amazon homepage",
                            },
                            "open_tabs": [
                                {"tab_id": 77, "title": "Inbox - work@company.org", "url": "https://mail.google.com/mail/u/1/"},
                            ],
                            "screenshot_base64": "aGVsbG8=",
                            "screenshot_mime": "image/jpeg",
                            "document": {"enabled": True, "name": "profile.txt", "content": "Full Name: Alex Rivera"},
                            "cooldown_providers": {"gemini": 30.0},
                            "switch_count": 1,
                        },
                    )
            finally:
                TaskHistoryDatabase.DB_PATH = orig_db
                AttachedDocumentStore.get_store().reset()

        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["actions"][0]["type"], "type")
        self.assertTrue(body["actions"][0]["submit"])
        self.assertEqual(body["model_info"]["provider"], "groq")
        self.assertEqual(body["provider_state"]["active_provider"], "groq")
        self.assertIn("gemini", body["provider_state"]["cooldown_providers"])

        self.assertEqual(len(captured_messages), 1)
        user_part = captured_messages[0][0].parts[1]
        self.assertIsInstance(user_part.content, list)
        self.assertIsInstance(user_part.content[1], BinaryContent)
        self.assertIn("Alex Rivera", user_part.content[0])
        self.assertIn("https://mail.google.com/mail/u/1/", user_part.content[0])

    def test_step_endpoint_validates_errors(self):
        client = TestClient(build_server_app())
        bad_json = client.post("/api/extension/step", content="{not-json", headers={"Content-Type": "application/json"})
        self.assertEqual(bad_json.status_code, 400)

        empty_task = client.post("/api/extension/step", json={"task": "   "})
        self.assertEqual(empty_task.status_code, 400)

        with patch("agent_core.extension_planner.construct_agent_llm", return_value=None):
            no_keys = client.post("/api/extension/step", json={"task": "Open github.com"})
            self.assertEqual(no_keys.status_code, 503)
            self.assertEqual(no_keys.json()["status"], "error")


class TestFrontendAndExtensionScripts(unittest.TestCase):
    def test_all_js_files_pass_node_syntax_check(self):
        if shutil.which("node") is None:
            self.skipTest("Node.js not available")

        js_files = [
            EXTENSION_DIR / "background.js",
            EXTENSION_DIR / "content_script.js",
            EXTENSION_DIR / "tab_inspector.js",
            EXTENSION_DIR / "popup.js",
            PROJECT_ROOT / "frontend" / "scripts" / "orchestrator_ui.js",
        ]
        for js_file in js_files:
            proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"Syntax check failed for {js_file}: {proc.stderr}")

    def test_background_guess_initial_url_and_ui_extension_flow(self):
        if shutil.which("node") is None:
            self.skipTest("Node.js not available")

        node_script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');

// 1. Verify guessInitialUrlFromTask inside background.js
const bgSrc = fs.readFileSync(path.join(process.cwd(), 'extension/background.js'), 'utf8');
const chromeStub = {
  runtime: {
    getManifest: () => ({ version: '1.0.0', name: 'Web Agent' }),
    onConnect: { addListener: () => {} },
    onMessage: { addListener: () => {} },
    lastError: null,
  },
  tabs: { onCreated: { addListener: () => {} }, onRemoved: { addListener: () => {} } },
  debugger: { onDetach: { addListener: () => {} } },
  storage: { session: { set: async () => {}, get: async () => ({}) } },
};
const bgCtx = {
  chrome: chromeStub,
  URL,
  console,
  setTimeout,
  clearTimeout,
  AbortController,
  Set,
  Map,
};
vm.runInNewContext(bgSrc, bgCtx);
assert.strictEqual(bgCtx.guessInitialUrlFromTask('Go to amazon.com and find smartphones'), 'https://www.amazon.com/');
assert.strictEqual(bgCtx.guessInitialUrlFromTask('Open https://github.com/trending now'), 'https://github.com/trending');
assert.strictEqual(bgCtx.guessInitialUrlFromTask('Find today AI news'), 'about:blank');
assert.strictEqual(
  bgCtx.guessInitialUrlFromTask('go to gmail and use already logged in gmail send email to meera_ak@msrit.edu containing hi'),
  'about:blank'
);
assert.strictEqual(
  bgCtx.guessInitialUrlFromTask('email summary to ops@acme.org using my open session'),
  'about:blank'
);

// 2. Verify frontend orchestrator_ui.js extension message bridge end-to-end
const uiSrc = fs.readFileSync(path.join(process.cwd(), 'frontend/scripts/orchestrator_ui.js'), 'utf8');
const elements = {};
function makeEl(id) {
  return {
    id,
    value: '',
    textContent: '',
    innerHTML: '',
    className: '',
    checked: id === 'useOpenBrowserCheckbox',
    disabled: false,
    style: { display: (id === 'cloudPermissionsModal' || id === 'unsupportedBrowserModal' ? 'none' : '') },
    dataset: {},
    children: [],
    scrollHeight: 0,
    scrollTop: 0,
    focus() {},
    scrollIntoView() {},
    addEventListener() {},
    appendChild(child) { this.children.push(child); },
    classList: { add() {}, remove() {}, toggle() {} },
  };
}
[
  'taskDirectiveInputBox', 'startExecutionButton', 'stopExecutionButton',
  'liveTerminalCard', 'summaryDisplayCard', 'summaryContentContainer',
  'summaryStatusHeading', 'humanVerificationCard', 'verificationPromptMessage',
  'btnConfirmVerification', 'missingInfoWarningCard', 'missingInfoFieldsText',
  'missingInfoPromptMessage', 'btnContinueMissingInfo', 'navBrowserBadge',
  'browserIdentityPill', 'browserIdentityDot', 'browserIdentityText',
  'useOpenBrowserCheckbox', 'useOpenBrowserLabel', 'backgroundModeCheckbox',
  'openBrowserSetupNotice', 'openBrowserStatusBadge', 'openBrowserTitleText',
  'btnDownloadExtension', 'btnOpenLiveTab', 'btnOpenCloudPerms',
  'btnOpenBrowserInspect', 'btnCopyEdgeInspect', 'btnRecheckBrowserStatus',
  'cloudReadyNote', 'openBrowserInstructions', 'permissionStepsList',
  'logsDisplaySection', 'useAttachedDocToggle', 'activeModelPill',
  'activeModelPillText', 'liveActiveModelBadge', 'engineChainPill',
  'taskHistoryContainer', 'taskHistoryList', 'cloudPermissionsModal',
  'cloudPermsFeedbackBox', 'modalExtensionCard', 'permExtBadge',
  'btnModalDownloadExt', 'btnCopyModalExtUrl', 'modalExtInstallSteps', 'modalExtPageCode',
  'permPopupBadge', 'permClipboardBadge',
  'unsupportedBrowserBanner', 'unsupportedBrowserModal', 'toastContainer',
].forEach((id) => { elements[id] = makeEl(id); });

const postedMessages = [];
const windowListeners = {};
const winObj = {
  location: { hostname: 'web-agent-five.vercel.app', origin: 'https://web-agent-five.vercel.app', protocol: 'https:', href: 'https://web-agent-five.vercel.app/' },
  addEventListener(evt, fn) {
    if (!windowListeners[evt]) windowListeners[evt] = [];
    windowListeners[evt].push(fn);
  },
  postMessage(data, _origin) {
    postedMessages.push(data);
  },
  open() {
    throw new Error('window.open must not be called when extension is connected');
  },
};
const docObj = {
  getElementById: (id) => elements[id] || null,
  createElement: (tag) => ({ tagName: tag, className: '', innerHTML: '', textContent: '', style: {} }),
  addEventListener: () => {},
};
const uiCtx = {
  window: winObj,
  document: docObj,
  navigator: { userAgent: 'Mozilla/5.0 Edg/131.0.0.0' },
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  setTimeout,
  clearTimeout,
  console,
  Math,
  Date,
  Object,
  Array,
  JSON,
  Boolean,
  Number,
  String,
  encodeURIComponent,
};
vm.createContext(uiCtx);
vm.runInContext(uiSrc, uiCtx);

function emitFromExt(data) {
  (windowListeners.message || []).forEach((fn) => fn({ source: winObj, origin: winObj.location.origin, data }));
}

// 2a-pre. Unsupported browser shows "Switch to Edge or Chrome" BEFORE permissions modal
vm.runInContext("detectedClientBrowser = detectClientBrowserSync('Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0')", uiCtx);
uiCtx.applyClientBrowserUi();
uiCtx.openCloudPermissionsModal();
assert.strictEqual(elements.unsupportedBrowserModal.style.display, 'block');
assert.strictEqual(elements.cloudPermissionsModal.style.display, 'none');
elements.unsupportedBrowserModal.style.display = 'none';
vm.runInContext("detectedClientBrowser = detectClientBrowserSync('Mozilla/5.0 Edg/131.0.0.0'); unsupportedModalDismissed = false;", uiCtx);
uiCtx.applyClientBrowserUi();

// 2a. First-time remote visitor without extension sees download extension card inside permissions modal
uiCtx.maybeShowFirstTimeCloudPermissions();
assert.strictEqual(elements.cloudPermissionsModal.style.display, 'block');
assert.strictEqual(elements.permExtBadge.textContent, 'Download Once');
assert.strictEqual(elements.btnModalDownloadExt.style.display, 'inline-flex');
assert.strictEqual(elements.btnCopyModalExtUrl.style.display, 'inline-flex');
assert.strictEqual(elements.modalExtPageCode.textContent, 'edge://extensions');
uiCtx.onModalExtensionDownloadClicked();
assert.strictEqual(elements.cloudPermsFeedbackBox.style.display, 'block');
assert(elements.cloudPermsFeedbackBox.textContent.includes('Load unpacked'));

emitFromExt({ source: 'web-agent-extension', type: 'WEB_AGENT_EXT_PONG', version: '1.0.0' });
assert.strictEqual(vm.runInContext('extensionConnected', uiCtx), true);
assert.strictEqual(elements.cloudPermissionsModal.style.display, 'none');
uiCtx.openCloudPermissionsModal();
assert.strictEqual(elements.permExtBadge.textContent, 'Connected');
assert.strictEqual(elements.btnModalDownloadExt.style.display, 'none');
assert.strictEqual(elements.btnCopyModalExtUrl.style.display, 'none');
uiCtx.closeCloudPermissionsModal(false);
assert(elements.navBrowserBadge.textContent.includes('Extension'));
assert.strictEqual(elements.openBrowserStatusBadge.textContent, 'Ready: Real Next-Tab Mode');
assert.strictEqual(elements.btnDownloadExtension.style.display, 'none');

elements.taskDirectiveInputBox.value = 'Open amazon.com and find deals';
uiCtx.triggerBrowserWorkflow();
const startMsg = postedMessages.find((m) => m.type === 'WEB_AGENT_EXT_START');
assert(startMsg, 'Expected WEB_AGENT_EXT_START postMessage');
assert.strictEqual(startMsg.payload.task, 'Open amazon.com and find deals');
assert.strictEqual(elements.startExecutionButton.disabled, true);

emitFromExt({
  source: 'web-agent-extension',
  type: 'WEB_AGENT_EXT_EVENT',
  eventType: 'EXT_VERIFICATION_REQUIRED',
  payload: { reason: 'CAPTCHA detected', tabId: 42 },
});
assert.strictEqual(elements.humanVerificationCard.style.display, 'block');
uiCtx.confirmVerificationDone();
assert(postedMessages.some((m) => m.type === 'WEB_AGENT_EXT_RESUME_VERIFICATION'));
assert.strictEqual(elements.humanVerificationCard.style.display, 'none');

emitFromExt({
  source: 'web-agent-extension',
  type: 'WEB_AGENT_EXT_EVENT',
  eventType: 'EXT_DONE',
  payload: { succeeded: true, result: 'Done cleanly', steps: 2, tabId: 42 },
});
assert.strictEqual(elements.startExecutionButton.disabled, false);
assert(elements.summaryContentContainer.innerHTML.includes('Done cleanly'));

// 3. Verify content_script.js enforces Web Agent DOM guard & relays port messages
const csSrc = fs.readFileSync(path.join(process.cwd(), 'extension/content_script.js'), 'utf8');
const portSent = [];
const csListeners = [];
const csWindowReplies = [];
let clearedInterval = false;
let portMsgHandler = null;
const csWin = {
  location: { origin: 'https://web-agent-five.vercel.app' },
  addEventListener(evt, fn) { if (evt === 'message') csListeners.push(fn); },
  setInterval: () => 999,
  clearInterval: () => { clearedInterval = true; },
  setTimeout,
  postMessage(data) { csWindowReplies.push(data); },
};
let hasDomMarkers = false;
const csDoc = {
  readyState: 'complete',
  getElementById: (id) => (hasDomMarkers && ['taskDirectiveInputBox', 'startExecutionButton', 'liveTerminalCard'].includes(id) ? {} : null),
  addEventListener: () => {},
};
const csCtx = {
  window: csWin,
  document: csDoc,
  chrome: {
    runtime: {
      id: 'ext-id-123',
      getManifest: () => ({ version: '1.0.0', name: 'Web Agent Companion' }),
      connect: () => ({
        postMessage: (m) => portSent.push(m),
        onMessage: { addListener: (fn) => { portMsgHandler = fn; } },
        onDisconnect: { addListener: () => {} },
      }),
      lastError: null,
    },
  },
  String,
  Boolean,
  Object,
  Date,
};
vm.runInNewContext(csSrc, csCtx);
// Without Web Agent DOM markers, start message must be ignored:
csListeners[0]({ source: csWin, origin: csWin.location.origin, data: { source: 'web-agent-page', type: 'WEB_AGENT_EXT_START', payload: { task: 'x' } } });
assert.strictEqual(portSent.length, 0);
// With Web Agent DOM markers present, start relays cleanly to background port:
hasDomMarkers = true;
csListeners[0]({ source: csWin, origin: csWin.location.origin, data: { source: 'web-agent-page', type: 'WEB_AGENT_EXT_START', payload: { task: 'Open amazon.com' } } });
assert.strictEqual(portSent.length, 1);
assert.strictEqual(portSent[0].type, 'START_TASK');
assert.strictEqual(portSent[0].payload.task, 'Open amazon.com');
// Simulated EXT_DONE clears keepalive timer and forwards to page:
portMsgHandler({ type: 'EXT_DONE', succeeded: true, result: 'ok' });
assert.strictEqual(clearedInterval, true);
assert(csWindowReplies.some((m) => m.type === 'WEB_AGENT_EXT_EVENT' && m.eventType === 'EXT_DONE'));
console.log('UI_EXTENSION_VM_OK');
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"Node VM check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        self.assertIn("UI_EXTENSION_VM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
