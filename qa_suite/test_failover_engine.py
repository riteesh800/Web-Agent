import unittest
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.test import TestModel

suite_directory = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if suite_directory not in sys.path:
    sys.path.insert(0, suite_directory)

from agent_core.provider_failover import (
    ExecutionHandoffHistory,
    ProviderSlot,
    ResilientModelBridge,
    construct_agent_llm,
)
from core_config.history_db import TaskHistoryDatabase


class MockEngineStub(TestModel):
    def __init__(self, simulate_failure=False, output_verdict="success_payload"):
        super().__init__()
        self.simulate_failure = simulate_failure
        self.output_verdict = output_verdict
        self.call_tally = 0

    async def request(self, message_sequence, tuning_params, call_parameters):
        self.call_tally += 1
        if self.simulate_failure:
            raise RuntimeError("Simulated Primary 429 Rate Limit")
        return self.output_verdict


class SlowEngineStub(TestModel):
    def __init__(self, delay_s=1.0, output_verdict="slow_verdict"):
        super().__init__()
        self.delay_s = delay_s
        self.output_verdict = output_verdict
        self.call_tally = 0

    async def request(self, message_sequence, tuning_params, call_parameters):
        self.call_tally += 1
        await asyncio.sleep(self.delay_s)
        return self.output_verdict


class TestFailoverEngine(unittest.TestCase):
    def test_primary_engine_success(self):
        lead_stub = MockEngineStub(simulate_failure=False, output_verdict="primary_verdict")
        sub_stub = MockEngineStub(simulate_failure=False, output_verdict="backup_verdict")

        captured_logs = []
        bridge_adapter = ResilientModelBridge(
            primary_engine=lead_stub,
            secondary_engine=sub_stub,
            turnaround_limit=2.0,
            status_broadcaster=captured_logs.append,
        )

        runtime_loop = asyncio.new_event_loop()
        returned_outcome = runtime_loop.run_until_complete(bridge_adapter.request([], None, None))
        runtime_loop.close()

        self.assertEqual(returned_outcome, "primary_verdict")
        self.assertEqual(bridge_adapter.active_tier, "gemini")
        self.assertEqual(lead_stub.call_tally, 1)
        self.assertEqual(sub_stub.call_tally, 0)

    def test_failover_to_secondary_engine(self):
        lead_stub = MockEngineStub(simulate_failure=True)
        sub_stub = MockEngineStub(simulate_failure=False, output_verdict="backup_verdict")

        captured_logs = []
        bridge_adapter = ResilientModelBridge(
            primary_engine=lead_stub,
            secondary_engine=sub_stub,
            turnaround_limit=2.0,
            status_broadcaster=captured_logs.append,
        )

        runtime_loop = asyncio.new_event_loop()
        returned_outcome = runtime_loop.run_until_complete(bridge_adapter.request([], None, None))
        runtime_loop.close()

        self.assertEqual(returned_outcome, "backup_verdict")
        self.assertEqual(bridge_adapter.active_tier, "groq")
        self.assertEqual(lead_stub.call_tally, 1)
        self.assertEqual(sub_stub.call_tally, 1)
        self.assertTrue(any("fallback" in entry.lower() or "fault" in entry.lower() for entry in captured_logs))

    def test_primary_timeout_triggers_failover_and_cooldown(self):
        lead_stub = SlowEngineStub(delay_s=0.5, output_verdict="too_slow")
        sub_stub = MockEngineStub(simulate_failure=False, output_verdict="fast_backup")

        bridge_adapter = ResilientModelBridge(
            primary_engine=lead_stub,
            secondary_engine=sub_stub,
            turnaround_limit=0.1,
            primary_cooldown_s=5.0,
        )

        async def _run():
            first = await bridge_adapter.request([], {"thinking": "low", "max_retries": 2}, None)
            second = await bridge_adapter.request([], {"thinking": "low", "max_retries": 2}, None)
            return first, second

        first, second = asyncio.run(_run())
        self.assertEqual(first, "fast_backup")
        self.assertEqual(second, "fast_backup")
        # Second call skips timed-out primary during cooldown
        self.assertEqual(lead_stub.call_tally, 1)
        self.assertEqual(sub_stub.call_tally, 2)

    def test_tri_engine_gemini_to_groq_to_openrouter_and_handoff_history(self):
        class ScriptedStub(TestModel):
            def __init__(self, handler, name):
                super().__init__()
                self.handler = handler
                self._name = name
                self.calls = []

            @property
            def model_name(self):
                return self._name

            async def request(self, message_sequence, tuning_params, call_parameters):
                self.calls.append((list(message_sequence), tuning_params))
                return await self.handler(len(self.calls), message_sequence, tuning_params)

        async def gemini_handler(n, msgs, params):
            if n == 1:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="python", args={"code": "bu.goto('https://example.com')"}, tool_call_id="c1")],
                    model_name="gemini-3.5-flash-lite",
                )
            raise RuntimeError("429 RESOURCE_EXHAUSTED: Gemini quota hit")

        async def groq_handler(n, msgs, params):
            if n == 1:
                # Must receive handoff context describing Gemini's step 1
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="python", args={"code": "bu.click(5)"}, tool_call_id="c2")],
                    model_name="qwen/qwen3.8-27b",
                )
            raise RuntimeError("413 tokens per minute (TPM) limit exceeded on Groq")

        async def openrouter_handler(n, msgs, params):
            return ModelResponse(
                parts=[ToolCallPart(tool_name="finish", args={"result": "Completed from step 3"}, tool_call_id="c3")],
                model_name="nvidia/nemotron-3.5-super-vl:free",
            )

        gemini_stub = ScriptedStub(gemini_handler, "gemini-3.5-flash-lite")
        groq_stub = ScriptedStub(groq_handler, "qwen/qwen3.8-27b")
        or_stub = ScriptedStub(openrouter_handler, "nvidia/nemotron-3.5-super-vl:free")

        events = []
        bridge = ResilientModelBridge(
            providers=[
                ProviderSlot(provider_id="gemini", model=gemini_stub, model_name="gemini-3.5-flash-lite", timeout_s=2.0),
                ProviderSlot(provider_id="groq", model=groq_stub, model_name="qwen/qwen3.8-27b", timeout_s=2.0),
                ProviderSlot(provider_id="openrouter", model=or_stub, model_name="nvidia/nemotron-3.5-super-vl:free", timeout_s=2.0),
            ],
            turnaround_limit=2.0,
            primary_cooldown_s=10.0,
            event_broadcaster=events.append,
            task_goal="Visit example.com and extract data",
        )

        async def _scenario():
            m0 = ModelRequest(parts=[UserPromptPart("Visit example.com and extract data")])
            r1 = await bridge.request([m0], {"thinking": "low"}, None)
            self.assertEqual(bridge.active_tier, "gemini")

            m1 = ModelRequest(parts=[ToolReturnPart(tool_name="python", content="URL: https://example.com\nLoaded", tool_call_id="c1")])
            # Step 2: Gemini fails -> Groq takes over with Step 1 history
            r2 = await bridge.request([m0, r1, m1], {"thinking": "low"}, None)
            self.assertEqual(bridge.active_tier, "groq")
            self.assertEqual(r2.model_name, "qwen/qwen3.8-27b")
            groq_seen_text = " ".join(
                str(p.content) for m in groq_stub.calls[0][0] if isinstance(m, ModelRequest) for p in m.parts
            )
            self.assertIn("MODEL HANDOFF HISTORY", groq_seen_text)
            self.assertIn("https://example.com", groq_seen_text)

            m2 = ModelRequest(parts=[ToolReturnPart(tool_name="python", content="Clicked item 5", tool_call_id="c2")])
            # Step 3: Groq runs first (sticky), hits TPM error -> Gemini is still in cooldown -> OpenRouter takes over
            r3 = await bridge.request([m0, r1, m1, r2, m2], {"thinking": "low"}, None)
            self.assertEqual(bridge.active_tier, "openrouter")
            self.assertEqual(r3.model_name, "nvidia/nemotron-3.5-super-vl:free")
            or_seen_text = " ".join(
                str(p.content) for m in or_stub.calls[0][0] if isinstance(m, ModelRequest) for p in m.parts
            )
            self.assertIn("MODEL HANDOFF HISTORY", or_seen_text)
            self.assertIn("bu.click(5)", or_seen_text)

        asyncio.run(_scenario())

        self.assertEqual(bridge.switch_count, 2)
        self.assertEqual(len(bridge.handoff_history.switches), 2)
        self.assertEqual([e["status"] for e in events], ["active", "switched", "switched"])
        self.assertEqual([e["provider"] for e in events], ["gemini", "groq", "openrouter"])

    def test_groq_switches_to_gemini_when_cooldown_elapsed(self):
        class FailOnceStub(TestModel):
            def __init__(self, fail_on_calls, text_out):
                super().__init__()
                self.fail_on_calls = set(fail_on_calls)
                self.text_out = text_out
                self.count = 0

            async def request(self, message_sequence, tuning_params, call_parameters):
                self.count += 1
                if self.count in self.fail_on_calls:
                    raise RuntimeError("Simulated provider error")
                return ModelResponse(parts=[TextPart(content=self.text_out)], model_name=self.text_out)

        gemini_stub = FailOnceStub({1}, "gemini_recovered")
        groq_stub = FailOnceStub({2}, "groq_step")
        or_stub = FailOnceStub(set(), "openrouter_step")

        bridge = ResilientModelBridge(
            providers=[
                ProviderSlot(provider_id="gemini", model=gemini_stub, model_name="gemini-3.5-flash-lite", timeout_s=1.0),
                ProviderSlot(provider_id="groq", model=groq_stub, model_name="qwen/qwen3.8-27b", timeout_s=1.0),
                ProviderSlot(provider_id="openrouter", model=or_stub, model_name="openrouter/free", timeout_s=1.0),
            ],
            turnaround_limit=1.0,
            primary_cooldown_s=0.05,
        )

        async def _run():
            # Step 1: Gemini fails -> Groq takes over
            r1 = await bridge.request([], None, None)
            self.assertEqual(bridge.active_tier, "groq")
            self.assertEqual(r1.parts[0].content, "groq_step")
            # Wait for Gemini cooldown to expire
            await asyncio.sleep(0.08)
            # Step 2: Groq fails -> Gemini is now available again so it switches back to Gemini
            r2 = await bridge.request([], None, None)
            self.assertEqual(bridge.active_tier, "gemini")
            self.assertEqual(r2.parts[0].content, "gemini_recovered")

        asyncio.run(_run())

    def test_token_hit_compacts_history_and_image_rejection_strips_images(self):
        class RepairTestStub(TestModel):
            def __init__(self, fail_mode):
                super().__init__()
                self.fail_mode = fail_mode
                self.seen_lengths = []
                self.calls = 0

            async def request(self, message_sequence, tuning_params, call_parameters):
                self.calls += 1
                self.seen_lengths.append(len(message_sequence))
                if self.calls == 1:
                    if self.fail_mode == "token":
                        raise RuntimeError("413 context_length_exceeded: too many tokens")
                    if self.fail_mode == "image":
                        raise RuntimeError("400 Invalid request: image_url not supported by this model")
                # Ensure images were stripped on image retry
                if self.fail_mode == "image":
                    for m in message_sequence:
                        for p in getattr(m, "parts", []):
                            if isinstance(getattr(p, "content", None), list):
                                for item in p.content:
                                    if isinstance(item, BinaryContent):
                                        raise AssertionError("BinaryContent should have been stripped")
                return ModelResponse(parts=[TextPart(content="recovered_ok")], model_name="stub")

        # 1. Token compaction retry
        token_stub = RepairTestStub("token")
        bridge_tok = ResilientModelBridge(
            providers=[ProviderSlot(provider_id="groq", model=token_stub, model_name="qwen/qwen3.8-27b", timeout_s=2.0)],
            turnaround_limit=2.0,
        )
        m0 = ModelRequest(parts=[UserPromptPart("Long task")])
        r1 = ModelResponse(parts=[ToolCallPart(tool_name="python", args={"code": "step1()"}, tool_call_id="t1")])
        m1 = ModelRequest(parts=[ToolReturnPart(tool_name="python", content="A" * 5000, tool_call_id="t1")])
        r2 = ModelResponse(parts=[ToolCallPart(tool_name="python", args={"code": "step2()"}, tool_call_id="t2")])
        m2 = ModelRequest(parts=[ToolReturnPart(tool_name="python", content="B" * 5000, tool_call_id="t2")])
        r3 = ModelResponse(parts=[ToolCallPart(tool_name="python", args={"code": "step3()"}, tool_call_id="t3")])
        m3 = ModelRequest(parts=[ToolReturnPart(tool_name="python", content="C" * 5000, tool_call_id="t3")])
        res_tok = asyncio.run(bridge_tok.request([m0, r1, m1, r2, m2, r3, m3], None, None))
        self.assertEqual(res_tok.parts[0].content, "recovered_ok")
        self.assertEqual(token_stub.calls, 2)
        self.assertLess(token_stub.seen_lengths[1], token_stub.seen_lengths[0])

        # 2. Image strip retry
        img_stub = RepairTestStub("image")
        bridge_img = ResilientModelBridge(
            providers=[ProviderSlot(provider_id="openrouter", model=img_stub, model_name="or-model", timeout_s=2.0)],
            turnaround_limit=2.0,
        )
        m_img = ModelRequest(parts=[ToolReturnPart(tool_name="python", content=["State", BinaryContent(data=b"123", media_type="image/png")], tool_call_id="t1")])
        res_img = asyncio.run(bridge_img.request([m0, r1, m_img], None, None))
        self.assertEqual(res_img.parts[0].content, "recovered_ok")
        self.assertEqual(img_stub.calls, 2)

    def test_empty_response_triggers_failover(self):
        class EmptyStub(TestModel):
            async def request(self, message_sequence, tuning_params, call_parameters):
                return ModelResponse(parts=[], model_name="empty-model")

        class GoodStub(TestModel):
            async def request(self, message_sequence, tuning_params, call_parameters):
                return ModelResponse(parts=[TextPart(content="valid_answer")], model_name="good-model")

        bridge = ResilientModelBridge(
            providers=[
                ProviderSlot(provider_id="gemini", model=EmptyStub(), model_name="gemini-3.5-flash-lite", timeout_s=1.0),
                ProviderSlot(provider_id="groq", model=GoodStub(), model_name="qwen/qwen3.8-27b", timeout_s=1.0),
            ],
            turnaround_limit=1.0,
        )
        res = asyncio.run(bridge.request([], None, None))
        self.assertEqual(res.parts[0].content, "valid_answer")
        self.assertEqual(bridge.active_tier, "groq")

    def test_construct_agent_llm_wires_tri_engine_and_subsets(self):
        with patch.dict(
            os.environ,
            {
                "GOOGLE_API_KEY": "AQ.test_gem",
                "GEMINI_API_KEY": "AQ.test_gem",
                "GROQ_API_KEY": "gsk_test_groq",
                "OPENROUTER_API_KEY": "sk-or-v1-test_or",
            },
            clear=False,
        ):
            with patch("core_config.environment_loader.ConfigRegistry.sync_environment"):
                bridge_all = construct_agent_llm(persist_history=False)
                self.assertIsInstance(bridge_all, ResilientModelBridge)
                self.assertEqual([p.provider_id for p in bridge_all.providers], ["gemini", "groq", "openrouter"])
                self.assertGreater(len(bridge_all.providers[2].fallback_models), 1)

        with patch(
            "core_config.environment_loader.ConfigRegistry.lookup_secret",
            side_effect=lambda k, alt=None: {
                "OPENROUTER_API_KEY": "sk-or-v1-only",
                "AI_ENGINE_TIMEOUT": None,
            }.get(k),
        ):
            bridge_or = construct_agent_llm(persist_history=False)
            self.assertIsInstance(bridge_or, ResilientModelBridge)
            self.assertEqual([p.provider_id for p in bridge_or.providers], ["openrouter"])

    def test_handoff_history_persists_to_database(self):
        orig_db = TaskHistoryDatabase.DB_PATH
        with tempfile.TemporaryDirectory() as tmpdir:
            TaskHistoryDatabase.DB_PATH = Path(tmpdir) / "handoff_test.db"
            try:
                hist = ExecutionHandoffHistory(
                    task_goal="Extract pricing table",
                    run_key="test_run_123",
                    persist_to_db=True,
                )
                resp = ModelResponse(
                    parts=[ToolCallPart(tool_name="python", args={"code": "bu.goto('https://shop.test')"}, tool_call_id="c1")],
                    model_name="gemini-3.5-flash-lite",
                )
                hist.record_response(resp, "gemini", "gemini-3.5-flash-lite")
                hist.record_switch("gemini", "gemini-3.5-flash-lite", "groq", "qwen/qwen3.8-27b", "rate limit (429)", 2)

                loaded = TaskHistoryDatabase.get_handoff_snapshot("test_run_123")
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded["active_provider"], "groq")
                self.assertEqual(len(loaded["steps"]), 1)
                self.assertEqual(len(loaded["switches"]), 1)
                self.assertEqual(loaded["switches"][0]["to_provider"], "groq")
            finally:
                TaskHistoryDatabase.DB_PATH = orig_db


if __name__ == "__main__":
    unittest.main()
