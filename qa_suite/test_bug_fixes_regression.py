import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.test import TestModel
from starlette.testclient import TestClient

suite_directory = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if suite_directory not in sys.path:
    sys.path.insert(0, suite_directory)

from agent_core.navigation_driver import BrowserSessionManager, HumanVerificationCoordinator
from agent_core.provider_failover import (
    ExecutionHandoffHistory,
    ProviderSlot,
    ResilientModelBridge,
    _truncate_text,
    analyze_provider_exception,
    execute_dialogue_query,
)
from backend.gateway import build_server_app
from core_config.environment_loader import ConfigRegistry, VaultManager
from core_config.history_db import TaskHistoryDatabase


class TestBugFixesRegression(unittest.TestCase):
    def test_numeric_setting_rejects_nan_and_inf(self):
        with patch.dict(os.environ, {"TEST_NUM_NAN": "nan", "TEST_NUM_INF": "inf", "TEST_NUM_NINF": "-inf"}):
            with patch.object(ConfigRegistry, "sync_environment"):
                self.assertEqual(ConfigRegistry.read_numeric_setting("TEST_NUM_NAN", 300.0), 300.0)
                self.assertEqual(ConfigRegistry.read_numeric_setting("TEST_NUM_INF", 300.0), 300.0)
                self.assertEqual(ConfigRegistry.read_numeric_setting("TEST_NUM_NINF", 300.0), 300.0)

    def test_vault_manager_anthropic_prefix_and_newline_guard(self):
        self.assertEqual(VaultManager.identify_service_label("sk-ant-api03-abc")[1], "Anthropic")
        self.assertEqual(VaultManager.identify_service_label("sk-proj-abc")[1], "OpenAI")
        ok, _, msg = VaultManager.set_provider_secret("groq", "gsk_line1\ngsk_line2")
        self.assertFalse(ok)
        self.assertIn("line breaks", msg)

    def test_handoff_db_deterministic_prune_same_second(self):
        orig_db = TaskHistoryDatabase.DB_PATH
        with tempfile.TemporaryDirectory() as tmpdir:
            TaskHistoryDatabase.DB_PATH = Path(tmpdir) / "prune_test.db"
            try:
                for i in range(1, 13):
                    TaskHistoryDatabase.save_handoff_snapshot(
                        run_key=f"run_{i:02d}",
                        task_text=f"Task {i}",
                        active_provider="gemini",
                        active_model="gemini-3-flash-preview",
                        steps=[],
                        switches=[],
                    )
                self.assertIsNone(TaskHistoryDatabase.get_handoff_snapshot("run_01"))
                self.assertIsNone(TaskHistoryDatabase.get_handoff_snapshot("run_02"))
                for i in range(3, 13):
                    self.assertIsNotNone(TaskHistoryDatabase.get_handoff_snapshot(f"run_{i:02d}"))
            finally:
                TaskHistoryDatabase.DB_PATH = orig_db

    def test_truncate_text_respects_small_budget(self):
        long_text = "A" * 500
        for limit in (200, 100, 50, 10, 0):
            out = _truncate_text(long_text, limit)
            self.assertLessEqual(len(out), limit)

    def test_project_messages_no_duplicate_when_cut_at_zero(self):
        hist = ExecutionHandoffHistory(task_goal="Demo")
        r0 = ModelResponse(parts=[ToolCallPart(tool_name="python", args={"code": "x=1"}, tool_call_id="c0")])
        m1 = ModelRequest(parts=[ToolReturnPart(tool_name="python", content="Z" * 500, tool_call_id="c0")])
        projected = hist.project_messages(
            [r0, m1],
            target_provider="groq",
            target_model="qwen/qwen3.8-27b",
            max_chars=100,
            switched=True,
            force_compact=True,
        )
        self.assertEqual(sum(1 for m in projected if m is r0), 1)

    def test_resilient_bridge_stream_propagates_consumer_errors(self):
        class FakeStreamModel(TestModel):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
                yield "stream_obj"

        bridge = ResilientModelBridge(
            providers=[
                ProviderSlot(provider_id="gemini", model=FakeStreamModel(), model_name="g1"),
                ProviderSlot(provider_id="groq", model=FakeStreamModel(), model_name="q1"),
            ],
            persist_history=False,
        )

        async def _run():
            async with bridge.request_stream([], None, None) as conduit:
                self.assertEqual(conduit, "stream_obj")
                raise ValueError("consumer_boom")

        with self.assertRaises(ValueError):
            asyncio.run(_run())

    def test_extract_task_conclusion_does_not_mask_error_with_stale_text(self):
        out = MagicMock()
        out.status = "error"
        out.final_result.return_value = None
        out.text = "Let me check that website..."
        out.output = "Let me check that website..."
        out.messages = [ModelResponse(parts=[TextPart(content="Let me check that website...")])]
        out.error = "429 RESOURCE_EXHAUSTED from Google Gemini"
        out.has_errors.return_value = True
        out.success = None
        out.steps = 1

        summary, is_valid = BrowserSessionManager.extract_task_conclusion(out)
        self.assertFalse(is_valid)
        self.assertIn("Google Gemini", summary)
        self.assertNotIn("Let me check that website", summary)

    def test_verification_resolve_emits_completed_event(self):
        coord = HumanVerificationCoordinator.get_coordinator()
        coord.reset()
        events = []
        coord.register_listener(events.append)

        async def _run():
            task = asyncio.create_task(coord.pause_for_verification("CAPTCHA"))
            await asyncio.sleep(0.03)
            self.assertTrue(coord.resolve_verification())
            await task

        try:
            asyncio.run(_run())
            self.assertEqual([e["type"] for e in events], ["verification_required", "verification_completed"])
        finally:
            coord.reset()

    def test_execute_dialogue_query_preserves_provider_errors(self):
        async def _run():
            with (
                patch("core_config.environment_loader.ConfigRegistry.lookup_secret", side_effect=lambda k, alt=None: "gsk_bad" if k == "GROQ_API_KEY" else None),
                patch("openai.OpenAI") as mock_openai,
            ):
                mock_openai.return_value.chat.completions.create.side_effect = RuntimeError("429 Too Many Requests from api.groq.com")
                with self.assertRaises(RuntimeError) as ctx:
                    await execute_dialogue_query("hello", [])
                diag = analyze_provider_exception(ctx.exception)
                self.assertIsNotNone(diag)
                self.assertEqual(diag["provider_title"], "Groq")
                self.assertEqual(diag["category"], "rate_limit")

        asyncio.run(_run())

    def test_gateway_json_validation_and_invalid_browser_mode(self):
        client = TestClient(build_server_app())

        bad_json_resp = client.post("/api/history", content="not-json", headers={"Content-Type": "application/json"})
        self.assertEqual(bad_json_resp.status_code, 400)

        null_task_resp = client.post("/api/history", json={"task": None, "succeeded": False})
        self.assertEqual(null_task_resp.status_code, 200)

        null_key_resp = client.post("/api/test-key", json={"provider": None, "key": None})
        self.assertEqual(null_key_resp.status_code, 200)
        self.assertFalse(null_key_resp.json()["success"])

        unauth_toggle = client.post("/api/document/toggle", json={"enabled": "false"})
        self.assertEqual(unauth_toggle.status_code, 401)

        orig_db = TaskHistoryDatabase.DB_PATH
        with tempfile.TemporaryDirectory() as td:
            TaskHistoryDatabase.DB_PATH = Path(td) / "bugfix_reg_test.db"
            TaskHistoryDatabase.initialize()
            try:
                signup = client.post(
                    "/api/auth/signup",
                    json={"name": "Regression User", "email": "reguser1@gmail.com", "password": "Password123"},
                )
                self.assertEqual(signup.status_code, 201)
                str_toggle = client.post("/api/document/toggle", json={"enabled": "false"})
                self.assertEqual(str_toggle.status_code, 200)
                self.assertFalse(str_toggle.json()["use_document"])
            finally:
                TaskHistoryDatabase.DB_PATH = orig_db

        with patch("agent_core.navigation_driver.find_browser_devtools_port", return_value=None), \
             patch("agent_core.navigation_driver.is_browser_running", return_value=True):
            chrome_resp = client.get("/api/run?task=test&browser_mode=chrome")
            self.assertEqual(chrome_resp.status_code, 200)
            self.assertIn("chrome://inspect/#remote-debugging", chrome_resp.text)

        firefox_resp = client.get("/api/run?task=test&browser_mode=firefox")
        self.assertEqual(firefox_resp.status_code, 200)
        self.assertIn("Google Chrome, Microsoft Edge, or Brave", firefox_resp.text)

        safari_resp = client.get("/api/run?task=test&browser=safari")
        self.assertEqual(safari_resp.status_code, 200)
        self.assertIn("Google Chrome, Microsoft Edge, or Brave", safari_resp.text)

    def test_frontend_markdown_sanitization_and_chat_error_history(self):
        client = TestClient(build_server_app())
        html = client.get("/").text
        # Input element must not be inside documentDropZone (avoids recursive click bubbling)
        dropzone_pos = html.index('id="documentDropZone"')
        file_input_pos = html.index('id="documentFileInput"')
        self.assertLess(file_input_pos, dropzone_pos)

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
        id, value: '', checked: false, disabled: false, textContent: '', innerHTML: '',
        className: '', style: { display: 'none' }, children: [], scrollTop: 0, scrollHeight: 0,
        appendChild(c) { this.children.push(c); }, addEventListener() {}, focus() {}, scrollIntoView() {},
    };
}
const elements = {};
for (const id of [
    'chatQueryInputBox', 'chatThreadDisplay', 'thinkingIndicatorBox', 'dispatchQueryButton',
    'engineChainPill', 'activeModelPill', 'activeModelPillText',
]) {
    elements[id] = createEl(id);
}

const chatBodies = [];
const sandbox = {
    console, JSON, encodeURIComponent, setTimeout, clearTimeout,
    // marked intentionally omitted to test offline fallback!
    fetch: async (url, opts) => {
        if (url === '/api/keys') {
            return { ok: true, json: async () => ({ openrouter: '', gemini: '', groq: '', openai: 'sk-test', anthropic: '' }) };
        }
        if (url === '/api/chat') {
            chatBodies.push(JSON.parse(opts.body));
            return { ok: false, status: 429, json: async () => ({ error: 'rate limit', reply: 'Limit hit' }) };
        }
        return { ok: true, json: async () => ({}) };
    },
    document: {
        getElementById: (id) => elements[id] || null,
        createElement: (tag) => createEl(tag),
        addEventListener: () => {},
    },
};

vm.runInNewContext(source, sandbox);

// 1. Offline marked fallback escapes XSS cleanly
const safeOffline = sandbox.renderSafeMarkdown('<script>alert(1)</script>\nHello');
assert.ok(!safeOffline.includes('<script>'));
assert.ok(safeOffline.includes('&lt;script&gt;'));

// 2. Sanitizer strips script/onerror/javascript: when marked IS present
sandbox.marked = { parse: (s) => s };
const sanitized = sandbox.renderSafeMarkdown('<img src=x onerror="alert(1)"><a href="javascript:evil()">x</a><script>bad()</script>');
assert.ok(!sanitized.includes('<script>'));
assert.ok(!sanitized.includes('onerror='));
assert.ok(!sanitized.includes('javascript:'));

// 3. OpenAI standby badge displays cleanly via fetchEnvKeys()
(async () => {
    await sandbox.fetchEnvKeys();
    assert.ok(elements.activeModelPillText.textContent.includes('Ready: OpenAI'));

    // 4. Failed /api/chat does not pollute conversationHistoryRecords on subsequent sends
    elements.chatQueryInputBox.value = 'Test question 1';
    await sandbox.sendUserQuery();
    elements.chatQueryInputBox.value = 'Test question 2';
    await sandbox.sendUserQuery();
    assert.strictEqual(chatBodies.length, 2);
    assert.strictEqual(chatBodies[1].history.length, 0);

    // 5. Slash-separated event handlers and unquoted javascript: URLs are stripped
    const xssSlash = sandbox.renderSafeMarkdown('<svg/onload=alert(1)><a href=javascript:alert(2)>link</a>');
    assert.ok(!xssSlash.includes('onload='));
    assert.ok(!xssSlash.includes('javascript:'));
    console.log('FRONTEND_REGRESSION_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node_bin, "-e", node_harness, script_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Frontend regression failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("FRONTEND_REGRESSION_OK", proc.stdout)

    def test_extension_planner_api_keys_override_and_chat_openai_fallback(self):
        from unittest.mock import AsyncMock
        from browser_use import ChatOpenAI
        from agent_core.extension_planner import _build_bridge_with_optional_overrides, plan_extension_step

        captured_env = {}

        def _fake_construct(**_kwargs):
            captured_env["GOOGLE_API_KEY"] = os.environ.get("GOOGLE_API_KEY")
            captured_env["GEMINI_API_KEY"] = os.environ.get("GEMINI_API_KEY")
            captured_env["GROQ_API_KEY"] = os.environ.get("GROQ_API_KEY")
            return None

        with (
            patch("core_config.environment_loader.ConfigRegistry.sync_environment"),
            patch("agent_core.extension_planner.construct_agent_llm", side_effect=_fake_construct),
            patch.dict(os.environ, {"GOOGLE_API_KEY": "orig_gem"}, clear=False),
        ):
            _build_bridge_with_optional_overrides(
                api_keys={"gemini": "AIzaSyOverride123", "groq": "gsk_Override456"},
                cooldown_providers=None,
                switch_count=0,
                logs=[],
            )
            self.assertEqual(captured_env["GOOGLE_API_KEY"], "AIzaSyOverride123")
            self.assertEqual(captured_env["GEMINI_API_KEY"], "AIzaSyOverride123")
            self.assertEqual(captured_env["GROQ_API_KEY"], "gsk_Override456")
            self.assertEqual(os.environ.get("GOOGLE_API_KEY"), "orig_gem")

        fake_resolved = MagicMock()
        fake_resolved.model_name = "gpt-4o"
        fake_resolved.request = AsyncMock(
            return_value=ModelResponse(
                parts=[TextPart(content='{"thought": "Done", "actions": [{"type": "finish", "succeeded": true, "result": "OK"}]}')]
            )
        )

        chat_openai_instance = ChatOpenAI("gpt-4o", api_key="sk-test-openai")
        with (
            patch("agent_core.extension_planner.construct_agent_llm", return_value=chat_openai_instance),
            patch("browser_use.llm.resolve_model", return_value=(fake_resolved, {})) as mock_resolve,
        ):
            result = asyncio.run(
                plan_extension_step({
                    "task": "Check status",
                    "step": "bad-int",
                    "max_steps": "bad-max",
                    "observation": {"url": "https://example.com", "title": "Example", "inputs": [], "items": []},
                })
            )
        mock_resolve.assert_called_once_with(chat_openai_instance)
        fake_resolved.request.assert_awaited_once()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["model_info"]["provider"], "openai")
        self.assertEqual(result["actions"][0]["type"], "finish")

    def test_missing_info_respects_user_slot_and_auth_security_fixes(self):
        from agent_core.document_context import AttachedDocumentStore, MissingInfoCoordinator
        from core_config.auth_manager import (
            create_session_cookie_value,
            signup_with_email_password,
            upsert_google_user,
            verify_token,
        )
        from core_config.history_db import ChatHistoryDatabase, UserDatabase

        orig_db = TaskHistoryDatabase.DB_PATH
        with tempfile.TemporaryDirectory() as td:
            TaskHistoryDatabase.DB_PATH = Path(td) / "sec_reg.db"
            TaskHistoryDatabase.initialize()
            store = AttachedDocumentStore.get_store()
            store.reset()
            coord = MissingInfoCoordinator.get_coordinator()
            coord.reset()
            try:
                # 1. MissingInfoCoordinator checks the exact user slot (not 'default')
                user_slot = "user:usr_slot_test"
                store.set_document("profile.txt", "name = Alice", slot_key=user_slot)
                store.set_use_document(True, slot_key=user_slot)

                async def _pause_user_slot():
                    worker = asyncio.create_task(
                        coord.pause_for_missing_info("Phone", slot_key=user_slot)
                    )
                    await asyncio.sleep(0.03)
                    store.set_use_document(False, slot_key=user_slot)
                    coord.resolve_continue()
                    return await worker

                out = asyncio.run(_pause_user_slot())
                self.assertIn("Attached Document Mode is now OFF", out)

                # 2. Local session secret does not invalidate when GOOGLE_API_KEY changes
                with (
                    patch("core_config.environment_loader.ConfigRegistry.sync_environment"),
                    patch.dict(
                        os.environ,
                        {
                            "WEB_AGENT_SESSION_SECRET": "",
                            "AUTH_SECRET": "",
                            "SESSION_SECRET": "",
                            "GOOGLE_OAUTH_CLIENT_SECRET": "",
                            "SUPABASE_SERVICE_ROLE_KEY": "",
                            "SUPABASE_KEY": "",
                            "GOOGLE_API_KEY": "",
                            "GEMINI_API_KEY": "",
                            "VERCEL": "",
                        },
                        clear=False,
                    ),
                ):
                    tok = create_session_cookie_value({"id": "usr_cookie_1", "email": "cookie1@gmail.com", "name": "C1"})
                    os.environ["GOOGLE_API_KEY"] = "AIzaSyAddedLater"
                    verified = verify_token(tok)
                    self.assertIsNotNone(verified)
                    self.assertEqual(verified["uid"], "usr_cookie_1")

                # 3. Pre-hijacked unverified password account loses password_hash upon Google link
                res, status = signup_with_email_password(
                    name="Victim",
                    email="victimuser99@gmail.com",
                    password="AttackerPass1!",
                    check_dns=False,
                )
                self.assertEqual(status, 201)
                upsert_google_user(
                    google_sub="google-sub-victim",
                    email="victimuser99@gmail.com",
                    name="Victim Real",
                )
                db_user = UserDatabase.get_by_email("victimuser99@gmail.com")
                self.assertEqual(db_user["auth_provider"], "google")
                self.assertIsNone(db_user["password_hash"])

                # 4. DELETE /api/chat/history clears only authenticated user's chat messages
                client = TestClient(build_server_app())
                self.assertEqual(client.delete("/api/chat/history").status_code, 401)
                s_resp = client.post(
                    "/api/auth/signup",
                    json={"name": "Chat Clear", "email": "chatclear1@gmail.com", "password": "Password123"},
                )
                self.assertEqual(s_resp.status_code, 201)
                uid = s_resp.json()["user"]["id"]
                ChatHistoryDatabase.record_turn(user_id=uid, user_message="Hi", assistant_reply="Hello")
                self.assertEqual(len(client.get("/api/chat/history").json()["messages"]), 2)
                del_resp = client.delete("/api/chat/history")
                self.assertEqual(del_resp.status_code, 200)
                self.assertTrue(del_resp.json()["success"])
                self.assertEqual(client.get("/api/chat/history").json()["messages"], [])
            finally:
                coord.reset()
                store.reset()
                TaskHistoryDatabase.DB_PATH = orig_db

    def test_dialogue_alternating_turns_and_provider_credit_attribution(self):
        # Verify OpenAI credit exhaustion isn't mislabeled as Browser-Use Cloud
        diag = analyze_provider_exception("OpenAI 402 Payment Required: insufficient credits")
        self.assertIsNotNone(diag)
        self.assertEqual(diag["provider_title"], "OpenAI")

        # Verify Anthropic receives strictly alternating user/assistant messages starting with user
        captured_kwargs = {}

        class _FakeMsgResp:
            content = [MagicMock(text="Anthropic OK")]

        class _FakeAnthropic:
            def __init__(self, **_kwargs):
                self.messages = MagicMock()
                self.messages.create.side_effect = self._create

            def _create(self, **kwargs):
                captured_kwargs.update(kwargs)
                return _FakeMsgResp()

        with (
            patch(
                "core_config.environment_loader.ConfigRegistry.lookup_secret",
                side_effect=lambda k, alt=None: "sk-ant-test" if k == "ANTHROPIC_API_KEY" else None,
            ),
            patch("anthropic.Anthropic", _FakeAnthropic),
        ):
            reply = asyncio.run(
                execute_dialogue_query(
                    "Final question",
                    [
                        {"role": "assistant", "text": "Orphan leading assistant"},
                        {"role": "user", "text": "First user"},
                        {"role": "user", "text": "Second user"},
                    ],
                )
            )
        self.assertEqual(reply, "Anthropic OK")
        msgs = captured_kwargs["messages"]
        self.assertEqual(msgs[0]["role"], "user")
        self.assertEqual(len(msgs), 1)
        self.assertIn("First user", msgs[0]["content"])
        self.assertIn("Second user", msgs[0]["content"])
        self.assertIn("Final question", msgs[0]["content"])

    def test_extension_tab_inspector_id_normalization_and_escape_modal_guard(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js runtime not available")

        inspector_path = os.path.join(suite_directory, "extension", "tab_inspector.js")
        ui_path = os.path.join(suite_directory, "frontend", "scripts", "orchestrator_ui.js")
        node_script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

// 1. Verify tab_inspector.js resolves el_1 / in_1 style IDs as well as numeric IDs
const inspSrc = fs.readFileSync(process.argv[1], 'utf8');
const fakeEl = {
  isConnected: true,
  tagName: 'INPUT',
  type: 'text',
  value: '',
  required: false,
  matches: (sel) => sel.includes('input'),
  getAttribute: (k) => (k === 'type' ? 'text' : k === 'aria-label' ? 'Search box' : null),
  getBoundingClientRect: () => ({ left: 10, top: 10, width: 120, height: 32, right: 130, bottom: 42 }),
  scrollIntoView() {},
  focus() {},
  dispatchEvent() {},
};
const inspCtx = {
  window: {},
  document: {
    title: 'Test',
    readyState: 'complete',
    body: { innerText: 'Hello' },
    documentElement: { scrollWidth: 800, scrollHeight: 600 },
    createTreeWalker: () => {
      let yielded = false;
      return { nextNode: () => (yielded ? null : (yielded = true, fakeEl)) };
    },
    querySelector: () => null,
  },
  location: { href: 'https://example.com' },
  NodeFilter: { SHOW_ELEMENT: 1 },
  HTMLInputElement: function() {},
  HTMLTextAreaElement: function() {},
  HTMLSelectElement: function() {},
  Event: function(t) { this.type = t; },
  KeyboardEvent: function(t) { this.type = t; },
  CSS: { escape: (s) => s },
  getComputedStyle: () => ({ paddingLeft: '0', paddingTop: '0' }),
  Map, Set, Array, Number, String, Boolean, JSON, Math, Object,
};
inspCtx.window = inspCtx;
vm.runInNewContext(inspSrc, inspCtx);
const snap = inspCtx.window.__webAgentExt.collectSnapshot({});
assert.strictEqual(snap.inputs[0].id, 1);
const resSet = inspCtx.window.__webAgentExt.domSetValue('in_1', '', 'laptop', { clear: true, submit: false });
assert.strictEqual(resSet.ok, true);
assert.strictEqual(fakeEl.value, 'laptop');

// 2. Verify Escape key does not set setup acknowledged when cloudPermissionsModal is closed
const uiSrc = fs.readFileSync(process.argv[2], 'utf8');
const storage = {};
let keydownHandler = null;
const makeEl = (id) => ({
  id, value: '', textContent: '', innerHTML: '', className: '', checked: false, disabled: false,
  dataset: {}, style: { display: 'none' }, children: [],
  addEventListener() {}, focus() {}, scrollIntoView() {}, appendChild() {},
});
const els = {
  apiConfigModal: makeEl('apiConfigModal'),
  unsupportedBrowserModal: makeEl('unsupportedBrowserModal'),
  cloudPermissionsModal: makeEl('cloudPermissionsModal'),
  authModal: makeEl('authModal'),
  useOpenBrowserCheckbox: makeEl('useOpenBrowserCheckbox'),
  backgroundModeCheckbox: makeEl('backgroundModeCheckbox'),
  openBrowserSetupNotice: makeEl('openBrowserSetupNotice'),
  taskDirectiveInputBox: makeEl('taskDirectiveInputBox'),
  chatQueryInputBox: makeEl('chatQueryInputBox'),
  authHeaderArea: makeEl('authHeaderArea'),
  btnOpenAuthModal: makeEl('btnOpenAuthModal'),
  authUserPill: makeEl('authUserPill'),
};
const uiCtx = {
  console, JSON, encodeURIComponent, setTimeout, clearTimeout, Math, Date, Object, Array, Boolean, Number, String,
  localStorage: { getItem: (k) => storage[k] || null, setItem: (k, v) => { storage[k] = v; } },
  window: { location: { hostname: 'web-agent-five.vercel.app', protocol: 'https:' }, addEventListener() {}, postMessage() {} },
  navigator: { userAgent: 'Mozilla/5.0 Chrome/145.0.0.0' },
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  document: {
    getElementById: (id) => els[id] || null,
    createElement: (t) => makeEl(t),
    addEventListener: (ev, fn) => {
      if (ev === 'DOMContentLoaded') fn();
      if (ev === 'keydown') keydownHandler = fn;
    },
  },
};
vm.runInNewContext(uiSrc, uiCtx);
keydownHandler({ key: 'Escape' });
assert.strictEqual(storage.web_agent_setup_ext_v1, undefined);
assert.strictEqual(vm.runInNewContext('unsupportedModalDismissed', uiCtx), false);
console.log('EXT_AND_MODAL_FIXES_OK');
"""
        proc = subprocess.run([node_bin, "-e", node_script, inspector_path, ui_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("EXT_AND_MODAL_FIXES_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
