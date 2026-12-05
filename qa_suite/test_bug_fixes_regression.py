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
    console.log('FRONTEND_REGRESSION_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node_bin, "-e", node_harness, script_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Frontend regression failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("FRONTEND_REGRESSION_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
