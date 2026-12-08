import asyncio
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models import ModelRequestParameters, ModelSettings
from pydantic_ai.models.test import TestModel


class TestSpeedOptimizations(unittest.TestCase):
    def test_fast_gemini_model_order_excludes_slow_or_flaky_candidates(self):
        from agent_core import provider_failover

        self.assertEqual(provider_failover.DEFAULT_GEMINI_MODEL, "gemini-3-flash-preview")
        self.assertEqual(provider_failover.DEFAULT_GEMINI_FALLBACK_MODELS[0], "gemini-3-flash-preview")
        self.assertNotIn("gemini-3.8-flash", provider_failover.DEFAULT_GEMINI_FALLBACK_MODELS)
        self.assertNotIn("gemini-3.1-flash-lite", provider_failover.DEFAULT_GEMINI_FALLBACK_MODELS)
        self.assertNotIn("gemini-3.5-flash-lite", provider_failover.DEFAULT_GEMINI_FALLBACK_MODELS)

    def test_resilient_bridge_optimizes_google_thinking_and_respects_overrides(self):
        from agent_core.provider_failover import ProviderSlot, ResilientModelBridge

        captured_settings = []

        class GoogleModel(TestModel):
            def __init__(self, profile):
                super().__init__()
                self._custom_profile = profile

            @property
            def profile(self):
                return self._custom_profile

            async def request(self, msgs, settings, params):
                captured_settings.append(dict(settings or {}))
                return ModelResponse(parts=[TextPart(content="ok")], model_name="fake")

        bridge_g3 = ResilientModelBridge(
            providers=[
                ProviderSlot(
                    provider_id="gemini",
                    model=GoogleModel({"supports_thinking": True, "google_supports_minimal_thinking_level": True}),
                    model_name="gemini-3-flash-preview",
                    timeout_s=5.0,
                )
            ]
        )
        bridge_legacy = ResilientModelBridge(
            providers=[
                ProviderSlot(
                    provider_id="gemini",
                    model=GoogleModel({"supports_thinking": True, "google_supports_minimal_thinking_level": False}),
                    model_name="gemini-flash-latest",
                    timeout_s=5.0,
                )
            ]
        )

        async def _run():
            req = [ModelRequest(parts=[UserPromptPart("hi")])]
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_REASONING", None)
                os.environ.pop("AGENT_FAST_THINKING", None)
                await bridge_g3.request(req, ModelSettings(thinking="medium"), ModelRequestParameters())
                await bridge_legacy.request(req, ModelSettings(thinking="minimal"), ModelRequestParameters())

            with patch.dict(os.environ, {"AGENT_REASONING": "high"}):
                await bridge_g3.request(req, ModelSettings(thinking="medium"), ModelRequestParameters())

            with patch.dict(os.environ, {"AGENT_FAST_THINKING": "0"}):
                os.environ.pop("AGENT_REASONING", None)
                await bridge_g3.request(req, ModelSettings(thinking="medium"), ModelRequestParameters())

        asyncio.run(_run())
        self.assertEqual(captured_settings[0].get("thinking"), "minimal")
        self.assertEqual(captured_settings[1].get("thinking"), "low")
        self.assertEqual(captured_settings[2].get("thinking"), "medium")
        self.assertEqual(captured_settings[3].get("thinking"), "medium")

    def test_async_provider_pooling_reuses_per_loop_and_isolates_api_keys(self):
        from agent_core.provider_failover import _build_fast_google_model, _build_groq_models

        async def _check():
            g1 = _build_fast_google_model("AIzaSyKeyA_1111111111")
            g2 = _build_fast_google_model("AIzaSyKeyA_1111111111")
            g3 = _build_fast_google_model("AIzaSyKeyB_2222222222")
            self.assertIs(g1._provider, g2._provider)
            self.assertIsNot(g1._provider, g3._provider)

            q1 = _build_groq_models("gsk_KeyOne_1111111111")
            q2 = _build_groq_models("gsk_KeyOne_1111111111")
            q3 = _build_groq_models("gsk_KeyTwo_2222222222")
            self.assertIs(q1[0][1]._provider, q2[0][1]._provider)
            self.assertIsNot(q1[0][1]._provider, q3[0][1]._provider)
            return g1._provider

        p_first_loop = asyncio.run(_check())
        p_second_loop = asyncio.run(_check())
        self.assertIsNot(p_first_loop, p_second_loop)

    def test_execute_dialogue_query_prefers_fast_groq_short_chat_and_gemini_for_large_context(self):
        from agent_core.provider_failover import execute_dialogue_query

        call_order = []

        class FakeOpenAI:
            def __init__(self, *, base_url="", **_kw):
                self.base_url = base_url
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(create=self._create)
                )

            def _create(self, **_kw):
                call_order.append("groq" if "groq.com" in self.base_url else "openrouter")
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="Fast reply"))]
                )

        class FakeGenAIClient:
            def __init__(self, **_kw):
                self.models = SimpleNamespace(generate_content=self._gen)

            def _gen(self, **_kw):
                call_order.append("gemini")
                return SimpleNamespace(text="Gemini large-context reply")

        async def _run():
            env_keys = {
                "GROQ_API_KEY": "gsk_test_1234567890",
                "GOOGLE_API_KEY": "AIzaSy_test_1234567890",
                "OPENROUTER_API_KEY": "sk-or-v1-test_1234567890",
            }
            with (
                patch.dict(os.environ, env_keys, clear=False),
                patch("openai.OpenAI", FakeOpenAI),
                patch("google.genai.Client", FakeGenAIClient),
            ):
                call_order.clear()
                short_res = await execute_dialogue_query("Hello", [])
                self.assertEqual(short_res, "Fast reply")
                self.assertEqual(call_order, ["groq"])

                call_order.clear()
                large_res = await execute_dialogue_query("Summarize", [], context_brief="x" * 20_000)
                self.assertEqual(large_res, "Gemini large-context reply")
                self.assertEqual(call_order, ["gemini"])

        asyncio.run(_run())

    def test_extension_planner_batches_up_to_8_actions_and_uses_minimal_thinking(self):
        from agent_core.extension_planner import _normalize_actions, plan_extension_step
        from agent_core.provider_failover import ProviderSlot, ResilientModelBridge

        raw_actions = [
            {"type": "type", "element_id": f"in_{i}", "text_hint": f"Field {i}", "value": f"v{i}"}
            for i in range(10)
        ]
        normalized = _normalize_actions(raw_actions)
        self.assertEqual(len(normalized), 8)

        # Terminal actions must still terminate the batch cleanly without skipping.
        mixed = _normalize_actions([
            {"type": "type", "element_id": "in_1", "text_hint": "Name", "value": "Alice"},
            {"type": "navigate", "url": "https://example.com"},
            {"type": "click", "element_id": "el_1", "text_hint": "Should wait for next page"},
        ])
        self.assertEqual([a["type"] for a in mixed], ["type", "navigate"])

        recorded_settings = {}

        class FakeGoogleModel(TestModel):
            @property
            def profile(self):
                return {"supports_thinking": True, "google_supports_minimal_thinking_level": True}

            async def request(self, msgs, settings, params):
                recorded_settings.update(dict(settings or {}))
                return ModelResponse(
                    parts=[TextPart(content='{"thought": "Click Search", "actions": [{"type": "click", "element_id": "el_1", "text_hint": "Search"}]}')],
                    model_name="gemini-3-flash-preview",
                )

        bridge = ResilientModelBridge(
            providers=[ProviderSlot(provider_id="gemini", model=FakeGoogleModel(), model_name="gemini-3-flash-preview")]
        )

        async def _run():
            with (
                patch("agent_core.extension_planner.UserApiKeyDatabase.resolve_execution_key_context", return_value={"strict_explicit_only": False, "explicit_keys": {}}),
                patch("agent_core.extension_planner._build_bridge_with_optional_overrides", return_value=bridge),
            ):
                res = await plan_extension_step({
                    "task": "Search item",
                    "observation": {"url": "https://example.com", "title": "Ex"},
                    "step": 1,
                })
                self.assertEqual(res["status"], "ok")

        asyncio.run(_run())
        self.assertEqual(recorded_settings.get("thinking"), "minimal")
        self.assertEqual(recorded_settings.get("max_tokens"), 1024)

    def test_extension_background_lazy_inspector_contract(self):
        bg_path = Path(__file__).resolve().parent.parent / "extension" / "background.js"
        src = bg_path.read_text(encoding="utf-8")
        self.assertIn("__missingInspector", src)
        self.assertIn("ensureInspectorInjected(tabId)", src)
        # Ensure we no longer inject unconditionally before every invoke()
        call_inspector_block = src.split("async function callInspector")[1].split("async function captureTabState")[0]
        self.assertIn("if (first && first.__missingInspector)", call_inspector_block)
        self.assertNotIn("await sleep(650", src)

    def test_win32_process_check_and_speed_directives_preserve_all_rules(self):
        from agent_core.navigation_driver import BROWSER_SPEED_DIRECTIVES, is_browser_running

        with patch("agent_core.navigation_driver._win32_is_process_running", return_value=False):
            self.assertFalse(is_browser_running("chrome"))

        with (
            patch("agent_core.navigation_driver._win32_is_process_running", return_value=None),
            patch("agent_core.navigation_driver.subprocess.check_output", return_value="chrome.exe 1234 Console"),
        ):
            self.assertTrue(is_browser_running("chrome"))

        self.assertIn("ZERO-SKIPPING TASK CHECKLIST", BROWSER_SPEED_DIRECTIVES)
        self.assertIn("task_plan", BROWSER_SPEED_DIRECTIVES)
        self.assertIn("inspect_visual_grid()", BROWSER_SPEED_DIRECTIVES)
        self.assertIn("pause_for_human_verification", BROWSER_SPEED_DIRECTIVES)
        self.assertIn("NEVER skip any user requirement", BROWSER_SPEED_DIRECTIVES)

    def test_gateway_passes_bounded_context_chars_and_medium_reasoning(self):
        from starlette.testclient import TestClient
        from backend.gateway import build_server_app

        captured = []

        class FakeAgent:
            def __init__(self, **kwargs):
                captured.append(kwargs)

            async def run(self, **kwargs):
                return SimpleNamespace(status="completed", text="Done", errors=False, steps=1)

        fake_mgr = MagicMock()
        fake_mgr.acquire_session = AsyncMock(return_value=MagicMock(kind="chromium"))

        with (
            patch("backend.gateway.BrowserSessionManager.obtain_manager", return_value=fake_mgr),
            patch("backend.gateway.construct_agent_llm", return_value=MagicMock(get_active_info=lambda: {"provider": "gemini", "provider_label": "Google Gemini", "model": "gemini-3-flash-preview", "switch_count": 0})),
            patch("backend.gateway.Agent", FakeAgent),
            patch("backend.gateway.TaskHistoryDatabase.record_task", return_value=None),
        ):
            client = TestClient(build_server_app())
            resp = client.get("/api/run?task=Check+example&background=true&browser_mode=isolated")
            self.assertEqual(resp.status_code, 200)

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].get("reasoning"), "medium")
        self.assertEqual(captured[0].get("mode"), "ultrafast")
        self.assertIsInstance(captured[0].get("max_context_chars"), int)
        self.assertGreaterEqual(captured[0]["max_context_chars"], 20_000)

    def test_normal_chatbot_isolates_web_agent_context_and_routes_gemini_first(self):
        from starlette.testclient import TestClient
        from agent_core.provider_failover import execute_dialogue_query
        from backend.gateway import build_server_app

        seen_gemini = []
        call_order = []

        class FakeGenAIClient:
            def __init__(self, **_kw):
                self.models = SimpleNamespace(generate_content=self._gen)

            def _gen(self, **kwargs):
                call_order.append("gemini")
                seen_gemini.append(kwargs)
                return SimpleNamespace(text="General Gemini answer")

        class FakeOpenAI:
            def __init__(self, *, base_url="", **_kw):
                self.base_url = base_url
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            def _create(self, **_kw):
                call_order.append("groq")
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Groq"))])

        async def _run():
            env_keys = {
                "GROQ_API_KEY": "gsk_test_1234567890",
                "GOOGLE_API_KEY": "AIzaSy_test_1234567890",
            }
            with (
                patch.dict(os.environ, env_keys, clear=False),
                patch("google.genai.Client", FakeGenAIClient),
                patch("openai.OpenAI", FakeOpenAI),
            ):
                reply = await execute_dialogue_query(
                    "Explain gravity",
                    [],
                    context_brief="Secret Web Agent booking result: PVR Rs 250",
                    chat_mode="normal",
                )
                self.assertEqual(reply, "General Gemini answer")
                self.assertEqual(call_order, ["gemini"])
                self.assertNotIn("RESEARCH BRIEF", str(seen_gemini[0]))
                self.assertNotIn("PVR Rs 250", str(seen_gemini[0]))

        asyncio.run(_run())

        captured_calls = []

        async def _fake_exec(**kwargs):
            captured_calls.append(kwargs)
            return "Normal response"

        mock_store = MagicMock()
        mock_store.get_status.return_value = {"has_document": True}

        with (
            patch("backend.gateway.resolve_user_from_request", return_value={"id": "user_1", "email": "u@gmail.com"}),
            patch("backend.gateway.AttachedDocumentStore.get_store", return_value=mock_store),
            patch("backend.gateway.execute_dialogue_query", side_effect=_fake_exec),
            patch("backend.gateway.ChatHistoryDatabase.record_turn") as mock_record,
        ):
            client = TestClient(build_server_app())
            resp = client.post(
                "/api/chat",
                json={
                    "message": "Hi Gemini",
                    "context": "Old Web Agent scraped result",
                    "mode": "normal",
                },
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["reply"], "Normal response")
            self.assertEqual(body["mode"], "normal")
            self.assertFalse(body["saved_to_history"])
            self.assertFalse(body["document_consumed"])
            mock_store.clear_document.assert_not_called()
            mock_record.assert_not_called()
            self.assertEqual(captured_calls[0]["context_brief"], "")
            self.assertEqual(captured_calls[0]["chat_mode"], "normal")

    def test_frontend_chat_mode_switcher_isolates_threads_and_context(self):
        import subprocess
        script_path = (Path(__file__).resolve().parent.parent / "frontend" / "scripts" / "orchestrator_ui.js").as_posix()
        index_html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btnChatModeAgent"', index_html)
        self.assertIn('id="btnChatModeNormal"', index_html)
        self.assertIn("Web Agent Work", index_html)
        self.assertIn("Normal Chatbot", index_html)

        node_script = f"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const code = fs.readFileSync('{script_path}', 'utf8');

function makeEl(id) {{
  const el = {{
    id, value: '', checked: false, disabled: false, textContent: '', innerHTML: '', placeholder: '',
    style: {{ display: 'block' }}, children: [], attributes: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      toggle(c, force) {{ if (force === undefined) {{ if (this._set.has(c)) this._set.delete(c); else this._set.add(c); }} else if (force) this._set.add(c); else this._set.delete(c); }},
      contains(c) {{ return this._set.has(c); }},
    }},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    appendChild(child) {{ this.children.push(child); this.innerHTML += child.innerHTML || child.textContent || ''; }},
    focus() {{}}, scrollIntoView() {{}}, addEventListener() {{}},
  }};
  return el;
}}

const elements = {{}};
['btnChatModeAgent', 'btnChatModeNormal', 'researchMemoryBanner', 'findingsSnippetBody',
 'chatThreadDisplay', 'chatQueryInputBox', 'thinkingIndicatorBox', 'dispatchQueryButton',
 'chatQuickPrompts', 'useOwnApiToggle', 'toastContainer'].forEach(id => elements[id] = makeEl(id));

const chatRequests = [];
const sandbox = {{
  console, JSON, URL, encodeURIComponent, setTimeout, clearTimeout, Promise, Math, Date,
  marked: {{ parse: s => s }},
  localStorage: {{ getItem: () => null, setItem() {{}} }},
  navigator: {{ userAgent: 'Chrome/145.0.0.0' }},
  window: {{ location: {{ hostname: 'localhost', origin: 'http://localhost:5000', protocol: 'http:' }}, addEventListener() {{}} }},
  document: {{ getElementById: id => elements[id] || null, createElement: t => makeEl(t), addEventListener() {{}} }},
  fetch: async (url, opts) => {{
    if (url === '/api/chat') {{
      const parsed = JSON.parse(opts.body);
      chatRequests.push(parsed);
      return {{ ok: true, status: 200, json: async () => ({{ reply: parsed.mode === 'normal' ? 'Normal Reply' : 'Agent Reply' }}) }};
    }}
    return {{ ok: true, status: 200, json: async () => ({{}}) }};
  }},
}};
vm.runInNewContext(code, sandbox);

(async () => {{
  vm.runInNewContext("retainedResearchOutput = 'Scraped Movie Tickets';", sandbox);
  sandbox.routeFindingsToDialogue();
  assert.strictEqual(elements.researchMemoryBanner.style.display, 'flex');

  // 1. Default mode is Web Agent Work and includes both research context & lastWebAgentTask when present
  elements.chatQueryInputBox.value = 'What price did agent find?';
  await sandbox.sendUserQuery();
  assert.strictEqual(chatRequests[0].context, 'Scraped Movie Tickets');
  assert.strictEqual(chatRequests[0].mode, undefined);
  assert.strictEqual(elements.chatQuickPrompts.style.display, 'none');

  vm.runInNewContext("lastWebAgentTask = 'Find cheapest laptop';", sandbox);
  elements.chatQueryInputBox.value = 'What did I ask?';
  await sandbox.sendUserQuery();
  assert(chatRequests[1].context.includes('Find cheapest laptop'));
  assert(chatRequests[1].context.includes('Scraped Movie Tickets'));

  // 2. Switch to Normal Chatbot -> hides research banner, shows general suggestions, sends empty context + mode='normal'
  sandbox.switchChatMode('normal');
  assert.strictEqual(elements.researchMemoryBanner.style.display, 'none');
  assert.strictEqual(elements.chatQuickPrompts.style.display, 'flex');
  elements.chatQueryInputBox.value = 'Explain relativity';
  await sandbox.sendUserQuery();
  assert.strictEqual(chatRequests[2].context, '');
  assert.strictEqual(chatRequests[2].mode, 'normal');
  assert.strictEqual(chatRequests[2].history.length, 0);

  // 3. Clearing Normal Chatbot does not clear Web Agent Work history
  sandbox.resetDialogueHistory();
  sandbox.switchChatMode('agent');
  assert.strictEqual(elements.researchMemoryBanner.style.display, 'flex');
  assert.strictEqual(elements.chatQuickPrompts.style.display, 'none');
  assert.strictEqual(vm.runInNewContext("conversationHistoryRecords.length", sandbox), 4);
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
