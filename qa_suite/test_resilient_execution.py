"""Unit tests covering REPL helper injection, failover recovery, URL sanitization, and gateway defaults."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic_ai.models import Model
from starlette.testclient import TestClient

from agent_core import navigation_driver, provider_failover
from agent_core.repl_helpers import agent_helpers
from backend import gateway
from core_config.environment_loader import ConfigRegistry


class _DummyExecutionOutput:
    def __init__(self, *, status="completed", text="Reached payment page.", errors=False, success=None, steps=3, error=""):
        self.status = status
        self._text = text
        self._errors = errors
        if success is not None:
            self.success = success
        self.steps = steps
        self.error = error

    def final_result(self):
        return self._text

    def has_errors(self):
        return self._errors


class _FakeBridgeModel(Model):
    def __init__(self, model_name="fake-model"):
        super().__init__()
        self._name = model_name

    @property
    def model_name(self) -> str:
        return self._name

    @property
    def system(self) -> str:
        return "fake"

    async def request(self, messages, model_settings, model_request_parameters):
        raise NotImplementedError


class TestReplHelpersAndWorkspace(unittest.TestCase):
    def test_prepare_agent_workspace_installs_repl_helpers(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            ws = navigation_driver.prepare_agent_workspace(Path(tmp_dir))
            installed = ws / ".browser-use" / "agent-workspace" / "agent_helpers.py"
            self.assertEqual(ws, Path(tmp_dir))
            self.assertTrue(installed.exists())
            src = (navigation_driver.REPL_HELPERS_DIR / "agent_helpers.py").read_text(encoding="utf-8")
            self.assertEqual(installed.read_text(encoding="utf-8"), src)
            for fn_name in (
                "def smart_click(",
                "def dom_overview(",
                "def inspect_visual_grid(",
                "def wait_for_new_tab(",
                "def dismiss_overlays(",
                "def scroll_page(",
            ):
                self.assertIn(fn_name, src)

    def test_smart_click_stale_node_falls_back_to_text_hint_and_reports_new_tab(self):
        clicks = []
        tab_calls = {"count": 0}

        class _FakeBH:
            def list_tabs(self, include_chrome=False):
                tab_calls["count"] += 1
                if tab_calls["count"] == 1:
                    return [{"targetId": "T1", "url": "https://example.com", "title": "Home"}]
                return [
                    {"targetId": "T1", "url": "https://example.com", "title": "Home"},
                    {"targetId": "T2", "url": "https://accounts.google.com/signin", "title": "Sign in"},
                ]

            def js(self, expr):
                if "dialogs" in expr and "location.href" in expr:
                    return {"url": "https://example.com", "title": "Home", "dialogs": []}
                return {"ok": True, "x": 320.4, "y": 540.6, "label": "Continue with Google"}

            def cdp(self, method, **kwargs):
                if method == "DOM.resolveNode":
                    raise RuntimeError("No node found")
                return {}

            def click_at_xy(self, x, y):
                clicks.append((x, y))

        with patch.object(agent_helpers, "_bh", _FakeBH()), patch.object(agent_helpers.time, "sleep"):
            out = agent_helpers.smart_click(99, text_hint="Continue with Google")

        self.assertEqual(clicks, [(320.4, 540.6)])
        self.assertIn('[ok] smart_click "Continue with Google" at (320, 541)', out)
        self.assertIn("[NEW TAB OPENED: T2 (Sign in)]", out)

    def test_dom_overview_clips_long_urls_and_preserves_open_dialog(self):
        long_data_url = "data:text/html;charset=utf-8," + ("x" * 9000)

        class _FakeBH:
            def list_tabs(self, include_chrome=False):
                return [{"targetId": "T1", "url": long_data_url}, {"targetId": "T2", "url": "https://example.com"}]

            def js(self, expr):
                return {
                    "url": long_data_url,
                    "title": "Cinema Booking",
                    "sy": 400,
                    "ph": 3200,
                    "h": 800,
                    "dialogs": [
                        {
                            "text": "Select Format 2D 3D",
                            "controls": ['  * <button> "2D Hindi" @(610,420)'],
                        }
                    ],
                    "inputs": ['- <input type="text"> "Search city" val="" @(200,80)'],
                    "items": ['- button "Book tickets" @(500,700)'],
                }

        with patch.object(agent_helpers, "_bh", _FakeBH()):
            out = agent_helpers.dom_overview("Select Format")

        self.assertIn("tabs=2", out)
        self.assertIn("## OPEN DIALOG #1: Select Format 2D 3D", out)
        self.assertIn('* <button> "2D Hindi" @(610,420)', out)
        self.assertIn('button "Book tickets" @(500,700)', out)

    def test_inspect_visual_grid_formats_canvases_legends_and_clickable_counts(self):
        class _FakeBH:
            def js(self, expr):
                return {
                    "url": "https://tickets.example.com/seats",
                    "canvases": [{"x": 100, "y": 200, "w": 640, "h": 480, "id": "seatCanvas"}],
                    "headings": ["Gold Rs 220", "Silver Rs 180"],
                    "cells": [
                        {"t": "B4", "x": 140, "y": 280, "dis": False, "sel": True},
                        {"t": "B5", "x": 180, "y": 280, "dis": False, "sel": False},
                        {"t": "B6", "x": 220, "y": 280, "dis": True, "sel": False},
                    ],
                }

        with patch.object(agent_helpers, "_bh", _FakeBH()):
            out = agent_helpers.inspect_visual_grid()

        self.assertIn("[inspect_visual_grid] https://tickets.example.com/seats", out)
        self.assertIn("CANVASES (use screenshot() + click_at_xy):", out)
        self.assertIn("LABELS/TIERS/LEGEND: Gold Rs 220 | Silver Rs 180", out)
        self.assertIn("GRID ITEMS: total=3, clickable=2, disabled_or_sold=1", out)
        self.assertIn("[SEL]B4 @(140,280)", out)
        self.assertIn("B5 @(180,280)", out)
        self.assertNotIn("B6 @(220,280)", out)

    def test_wait_for_new_tab_waits_for_non_blank_url(self):
        snapshots = iter([
            [{"targetId": "T1", "url": "https://site.example.com"}],
            [
                {"targetId": "T1", "url": "https://site.example.com"},
                {"targetId": "T2", "url": "about:blank"},
            ],
            [
                {"targetId": "T1", "url": "https://site.example.com"},
                {"targetId": "T2", "url": "https://accounts.google.com/o/oauth2/auth"},
            ],
        ])

        class _FakeBH:
            def current_tab(self):
                return {"targetId": "T1"}

            def list_tabs(self, include_chrome=False):
                return next(snapshots)

        with patch.object(agent_helpers, "_bh", _FakeBH()), patch.object(agent_helpers.time, "sleep"):
            tab = agent_helpers.wait_for_new_tab(timeout=2.0)

        self.assertIsNotNone(tab)
        self.assertEqual(tab["targetId"], "T2")
        self.assertIn("accounts.google.com", tab["url"])

    def test_dismiss_overlays_and_scroll_page_delegate_to_bh(self):
        cdp_calls = []

        class _FakeBH:
            def cdp(self, method, **kwargs):
                cdp_calls.append((method, kwargs.get("type"), kwargs.get("key")))
                return {}

            def js(self, expr):
                if "window.scrollBy" in expr:
                    return {"sx": 0, "sy": 450, "w": 1280, "h": 800, "pw": 1280, "ph": 2400}
                return {"url": "https://example.com", "title": "Demo", "dialogs": []}

        with patch.object(agent_helpers, "_bh", _FakeBH()), patch.object(agent_helpers.time, "sleep"):
            esc_msg = agent_helpers.dismiss_overlays()
            scroll_res = agent_helpers.scroll_page(450, 0)

        self.assertEqual(
            cdp_calls,
            [
                ("Input.dispatchKeyEvent", "keyDown", "Escape"),
                ("Input.dispatchKeyEvent", "keyUp", "Escape"),
            ],
        )
        self.assertIn("Pressed Escape", esc_msg)
        self.assertEqual(scroll_res["sy"], 450)


class TestNavigationAndFailoverResilience(unittest.TestCase):
    def test_construct_agent_llm_configures_gemini_fallbacks_and_groq_guard(self):
        secrets = {
            ("GOOGLE_API_KEY", "GEMINI_API_KEY"): "gm-key-123",
            ("GROQ_API_KEY",): "groq-key-123",
            ("OPENROUTER_API_KEY",): None,
            ("OPENAI_API_KEY",): None,
            ("ANTHROPIC_API_KEY",): None,
            ("GEMINI_AGENT_MODEL",): None,
            ("GROQ_AGENT_MODEL",): None,
        }

        def _fake_lookup(*keys):
            return secrets.get(keys)

        def _fake_groq(api_key, *, timeout=28.0, candidate_names=None):
            return [(name, _FakeBridgeModel(name)) for name in (candidate_names or provider_failover.DEFAULT_GROQ_MODELS)]

        with patch.object(ConfigRegistry, "lookup_secret", side_effect=_fake_lookup), \
             patch.object(ConfigRegistry, "read_numeric_setting", return_value=28.0), \
             patch.object(provider_failover, "_build_groq_models", side_effect=_fake_groq):
            bridge = provider_failover.construct_agent_llm(persist_history=False)

        self.assertIsInstance(bridge, provider_failover.ResilientModelBridge)
        self.assertEqual(len(bridge.providers), 2)

        gemini_slot, groq_slot = bridge.providers[0], bridge.providers[1]
        self.assertEqual(gemini_slot.provider_id, "gemini")
        self.assertEqual(gemini_slot.model_name, provider_failover.DEFAULT_GEMINI_MODEL)
        self.assertNotIn("thinking", gemini_slot.model.settings or {})
        self.assertEqual(
            [name for name, _ in gemini_slot.fallback_models],
            list(provider_failover.DEFAULT_GEMINI_FALLBACK_MODELS),
        )
        self.assertGreaterEqual(gemini_slot.timeout_s, 28.0)

        self.assertEqual(groq_slot.provider_id, "groq")
        self.assertEqual(groq_slot.max_context_chars, 12_000)
        self.assertFalse(groq_slot.supports_images)
        self.assertEqual(
            [name for name, _ in groq_slot.fallback_models],
            list(provider_failover.DEFAULT_GROQ_MODELS),
        )

    def test_google_model_builder_does_not_force_low_thinking(self):
        captured = {}

        class _StubGoogleModel:
            def __init__(self, model_name, *, provider=None, settings=None):
                captured["model_name"] = model_name
                captured["settings"] = dict(settings or {})

        class _StubGoogleProvider:
            def __init__(self, api_key):
                captured["api_key"] = api_key

        with patch.dict(
            "sys.modules",
            {
                "pydantic_ai.models.google": SimpleNamespace(GoogleModel=_StubGoogleModel),
                "pydantic_ai.providers.google": SimpleNamespace(GoogleProvider=_StubGoogleProvider),
            },
        ):
            provider_failover._build_fast_google_model("k-test")

        self.assertEqual(captured["model_name"], provider_failover.DEFAULT_GEMINI_MODEL)
        self.assertNotIn("thinking", captured["settings"])

    def test_resilient_bridge_recovers_primary_slot_once_cooldown_expires(self):
        primary = provider_failover.ProviderSlot(provider_id="gemini", model=_FakeBridgeModel("gemini"), model_name="gemini", cooldown_until=100.0)
        secondary = provider_failover.ProviderSlot(provider_id="groq", model=_FakeBridgeModel("groq"), model_name="groq", cooldown_until=0.0)
        bridge = provider_failover.ResilientModelBridge(providers=[primary, secondary], persist_history=False)
        bridge._active_index = 1

        self.assertEqual(bridge._select_candidate_indices(50.0), [1, 0])
        self.assertEqual(bridge._select_candidate_indices(120.0), [0, 1])

    def test_extract_url_from_text_strips_escaped_newline_suffix(self):
        raw = r"Visit https://accounts.google.com/v3/signin\n[continue]"
        self.assertEqual(provider_failover._extract_url_from_text(raw), "https://accounts.google.com/v3/signin")

    def test_extract_task_conclusion_respects_explicit_false_success(self):
        out_false = _DummyExecutionOutput(status="completed", text="Gave up early", errors=False, success=False)
        msg_false, valid_false = navigation_driver.BrowserSessionManager.extract_task_conclusion(out_false)
        self.assertEqual(msg_false, "Gave up early")
        self.assertFalse(valid_false)

        out_true = _DummyExecutionOutput(status="completed", text="Stopped at payment gateway", errors=False, success=True)
        _, valid_true = navigation_driver.BrowserSessionManager.extract_task_conclusion(out_true)
        self.assertTrue(valid_true)

        out_legacy = _DummyExecutionOutput(status="completed", text="Legacy fake output", errors=False, success=None)
        _, valid_legacy = navigation_driver.BrowserSessionManager.extract_task_conclusion(out_legacy)
        self.assertTrue(valid_legacy)

    def test_is_ui_or_inspect_tab_url_filters_devtools_and_local_ui(self):
        self.assertTrue(navigation_driver._is_ui_or_inspect_tab_url("devtools://devtools/bundled/inspector.html"))
        self.assertTrue(navigation_driver._is_ui_or_inspect_tab_url("http://127.0.0.1:8000/", ui_netloc="127.0.0.1:8000"))
        self.assertFalse(navigation_driver._is_ui_or_inspect_tab_url("https://www.example.com/booking", ui_netloc="127.0.0.1:8000"))

    def test_gateway_passes_medium_reasoning_and_prepared_workspace(self):
        captured_agent_kwargs = []

        class _FakeBrowserHandle:
            kind = "isolated"
            _env = None

            async def start(self):
                return self

        class _FakeSessionManager:
            async def acquire_session(self, **kwargs):
                return _FakeBrowserHandle()

            async def terminate_session(self):
                return None

            extract_task_conclusion = staticmethod(
                navigation_driver.BrowserSessionManager.extract_task_conclusion
            )

        class _FakeAgent:
            def __init__(self, **kwargs):
                captured_agent_kwargs.append(kwargs)

            async def run(self):
                return _DummyExecutionOutput(status="completed", text="Reached checkout payment page", success=True)

        async def _fake_stop():
            return None

        fake_coord = SimpleNamespace(
            reset=lambda: None,
            register_listener=lambda cb: None,
            unregister_listener=lambda cb: None,
        )
        fake_doc_store = SimpleNamespace(
            set_use_document=lambda val: None,
            get_active_document=lambda expected_doc_id=None: None,
            register_toggle_listener=lambda cb: None,
            unregister_toggle_listener=lambda cb: None,
            is_enabled=lambda: False,
            get_document_snapshot=lambda: None,
        )
        fake_task_coord = SimpleNamespace(
            stop_requested=False,
            begin_run=lambda: ("run-test", asyncio.Event()),
            attach_task=lambda rid, task: None,
            finish_run=lambda run_id: None,
        )

        with tempfile.TemporaryDirectory() as tmp_ws:
            def _prep():
                return navigation_driver.prepare_agent_workspace(Path(tmp_ws))

            with patch.object(gateway.BrowserSessionManager, "obtain_manager", return_value=_FakeSessionManager()), \
                 patch.object(gateway, "construct_agent_llm", return_value=_FakeBridgeModel("stub")), \
                 patch.object(gateway, "Agent", _FakeAgent), \
                 patch.object(gateway, "prepare_agent_workspace", side_effect=_prep), \
                 patch.object(gateway.ConfigRegistry, "lookup_secret", return_value=None), \
                 patch.object(gateway.HumanVerificationCoordinator, "get_coordinator", return_value=fake_coord), \
                 patch.object(gateway.MissingInfoCoordinator, "get_coordinator", return_value=fake_coord), \
                 patch.object(gateway.AttachedDocumentStore, "get_store", return_value=fake_doc_store), \
                 patch.object(gateway.TaskExecutionCoordinator, "get_coordinator", return_value=fake_task_coord), \
                 patch.object(gateway.TaskHistoryDatabase, "record_task", return_value=None):
                client = TestClient(gateway.build_server_app())
                response = client.get("/api/run", params={"task": "Search movie tickets and stop at payment page"})

            self.assertEqual(response.status_code, 200)
            self.assertIn("Reached checkout payment page", response.text)
            self.assertEqual(len(captured_agent_kwargs), 1)
            kwargs = captured_agent_kwargs[0]
            self.assertEqual(kwargs.get("reasoning"), "medium")
            ws_path = kwargs.get("workspace")
            self.assertEqual(ws_path, Path(tmp_ws))
            self.assertTrue((ws_path / ".browser-use" / "agent-workspace" / "agent_helpers.py").exists())


if __name__ == "__main__":
    unittest.main()
