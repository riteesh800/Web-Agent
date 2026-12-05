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
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.test import TestModel
from starlette.testclient import TestClient

suite_directory = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if suite_directory not in sys.path:
    sys.path.insert(0, suite_directory)

from agent_core.document_context import (
    AttachedDocumentStore,
    MAX_DOCUMENT_BYTES,
    MissingInfoCoordinator,
    build_document_guided_directives,
    parse_document_entries,
    validate_document_payload,
)
from agent_core.navigation_driver import (
    BROWSER_SPEED_DIRECTIVES,
    BrowserSessionManager,
    HumanVerificationCoordinator,
    TaskExecutionCoordinator,
    build_verification_controller,
)
from agent_core.provider_failover import ProviderSlot, ResilientModelBridge
from backend.gateway import build_server_app
from core_config.history_db import TaskHistoryDatabase


SAMPLE_USER_DOC = (
    "name = hygenburge\n"
    "age = 24\n"
    "data of birth = 2/4/2002\n"
    "username = hgsd\n"
    "pasword = has53794h\n"
    "10th marks = 98\n"
    "are you ready to relocate = no\n"
)


class TestDocumentContextFeature(unittest.TestCase):
    def setUp(self):
        self._orig_db_path = TaskHistoryDatabase.DB_PATH
        self._tmp_dir = tempfile.TemporaryDirectory()
        TaskHistoryDatabase.DB_PATH = Path(self._tmp_dir.name) / "doc_ctx_test.db"
        TaskHistoryDatabase.initialize()
        AttachedDocumentStore.get_store().reset()
        MissingInfoCoordinator.get_coordinator().reset()
        HumanVerificationCoordinator.get_coordinator().reset()
        TaskExecutionCoordinator.get_coordinator().reset()

    def tearDown(self):
        AttachedDocumentStore.get_store().reset()
        MissingInfoCoordinator.get_coordinator().reset()
        HumanVerificationCoordinator.get_coordinator().reset()
        TaskExecutionCoordinator.get_coordinator().reset()
        TaskHistoryDatabase.DB_PATH = self._orig_db_path
        self._tmp_dir.cleanup()

    def test_validate_document_payload_accepts_txt_and_md_only(self):
        name_txt, text_txt, size_txt = validate_document_payload("profile.txt", SAMPLE_USER_DOC)
        self.assertEqual(name_txt, "profile.txt")
        self.assertIn("name = hygenburge", text_txt)
        self.assertGreater(size_txt, 0)

        name_md, text_md, _ = validate_document_payload("C:\\docs\\NOTES.MD", "## Info\n- **Name**: hygenburge\n")
        self.assertEqual(name_md, "NOTES.MD")
        self.assertIn("hygenburge", text_md)

        entries = parse_document_entries(text_txt)
        self.assertEqual(len(entries), 7)

        for bad_name in ("resume.pdf", "form.docx", "script.exe", "photo.png", "noext"):
            with self.assertRaises(ValueError):
                validate_document_payload(bad_name, "name = test")

        with self.assertRaises(ValueError):
            validate_document_payload("empty.txt", "   \n\t  ")

        with self.assertRaises(ValueError):
            validate_document_payload("binary.txt", b"hello\x00world")

        with self.assertRaises(ValueError):
            validate_document_payload("huge.txt", "a" * (MAX_DOCUMENT_BYTES + 1))

    def test_document_store_toggle_gating(self):
        store = AttachedDocumentStore.get_store()
        status = store.set_document("user_details.txt", SAMPLE_USER_DOC)
        self.assertTrue(status["has_document"])
        self.assertFalse(status["use_document"])
        self.assertEqual(status["field_count"], 7)
        self.assertEqual(status["line_count"], 7)

        # Toggle OFF -> get_active_document MUST return None
        self.assertIsNone(store.get_active_document())

        # Toggle ON -> get_active_document returns document
        store.set_use_document(True)
        active = store.get_active_document()
        self.assertIsNotNone(active)
        self.assertEqual(active["filename"], "user_details.txt")
        self.assertIn("pasword = has53794h", active["content"])

        # Clear removes document
        cleared = store.clear_document()
        self.assertFalse(cleared["has_document"])
        self.assertIsNone(store.get_active_document())

    def test_document_http_endpoints(self):
        client = TestClient(build_server_app())

        # Anonymous caller cannot upload/toggle/delete documents
        anon_get = client.get("/api/document")
        self.assertEqual(anon_get.status_code, 200)
        self.assertFalse(anon_get.json()["has_document"])
        self.assertTrue(anon_get.json()["auth_required"])
        self.assertEqual(client.post("/api/document", json={"filename": "a.txt", "content": "x = 1"}).status_code, 401)
        self.assertEqual(client.post("/api/document/toggle", json={"enabled": True}).status_code, 401)

        signup = client.post(
            "/api/auth/signup",
            json={"name": "Doc Tester", "email": "doctester@gmail.com", "password": "Password123"},
        )
        self.assertEqual(signup.status_code, 201)

        init_resp = client.get("/api/document")
        self.assertEqual(init_resp.status_code, 200)
        self.assertFalse(init_resp.json()["has_document"])
        self.assertFalse(init_resp.json()["use_document"])
        self.assertFalse(init_resp.json()["auth_required"])

        # Reject invalid extension
        bad_resp = client.post("/api/document", json={"filename": "data.pdf", "content": "name = test"})
        self.assertEqual(bad_resp.status_code, 400)
        self.assertFalse(bad_resp.json()["success"])
        self.assertIn(".txt or .md", bad_resp.json()["error"])

        # Upload valid .txt via JSON
        up_resp = client.post("/api/document", json={"filename": "candidate.txt", "content": SAMPLE_USER_DOC})
        self.assertEqual(up_resp.status_code, 200)
        up_data = up_resp.json()
        self.assertTrue(up_data["success"])
        self.assertTrue(up_data["has_document"])
        self.assertEqual(up_data["filename"], "candidate.txt")
        self.assertEqual(up_data["field_count"], 7)

        # Toggle ON and OFF
        on_resp = client.post("/api/document/toggle", json={"enabled": True})
        self.assertEqual(on_resp.status_code, 200)
        self.assertTrue(on_resp.json()["use_document"])

        off_resp = client.post("/api/document/toggle", json={"enabled": False})
        self.assertEqual(off_resp.status_code, 200)
        self.assertFalse(off_resp.json()["use_document"])

        # Upload valid .md via multipart if python-multipart available
        try:
            import multipart  # noqa: F401
            mp_resp = client.post(
                "/api/document",
                files={"file": ("profile.md", b"# Profile\nname = Alice\n", "text/markdown")},
            )
            self.assertEqual(mp_resp.status_code, 200)
            self.assertEqual(mp_resp.json()["filename"], "profile.md")
        except ImportError:
            pass

        # Delete clears attached doc
        del_resp = client.delete("/api/document")
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(del_resp.json()["has_document"])

    def test_missing_info_coordinator_pause_continue_and_stop(self):
        async def _test():
            coord = MissingInfoCoordinator.get_coordinator()
            events = []
            coord.register_listener(events.append)

            self.assertFalse(coord.resolve_continue())

            worker = asyncio.create_task(
                coord.pause_for_missing_info("Phone Number, Address", "Required on registration step 2")
            )
            await asyncio.sleep(0.05)

            self.assertTrue(coord.is_waiting)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["type"], "missing_info_required")
            self.assertEqual(events[0]["missing_fields"], "Phone Number, Address")
            self.assertIn("I don't know this information", events[0]["message"])

            AttachedDocumentStore.get_store().set_use_document(True)
            resumed = coord.resolve_continue()
            self.assertTrue(resumed)
            result_text = await worker
            self.assertIn("Continue", result_text)
            self.assertFalse(coord.is_waiting)
            self.assertEqual(events[-1]["type"], "missing_info_completed")

        asyncio.run(_test())

        # Verify TaskExecutionCoordinator.request_stop() resets MissingInfoCoordinator too
        async def _test_stop():
            task_coord = TaskExecutionCoordinator.get_coordinator()
            missing_coord = MissingInfoCoordinator.get_coordinator()
            run_id, _ = task_coord.begin_run()

            async def _blocked():
                await missing_coord.pause_for_missing_info("Phone Number")

            task = asyncio.create_task(_blocked())
            task_coord.attach_task(run_id, task)
            await asyncio.sleep(0.05)
            self.assertTrue(missing_coord.is_waiting)

            stopped = await task_coord.request_stop(terminate_browser=False)
            self.assertTrue(stopped)
            self.assertFalse(missing_coord.is_waiting)
            task_coord.finish_run(run_id)

        asyncio.run(_test_stop())

    def test_continue_missing_info_http_endpoint(self):
        async def _test():
            client = TestClient(build_server_app())
            idle_resp = client.post("/api/continue-missing-info", json={})
            self.assertEqual(idle_resp.status_code, 200)
            self.assertFalse(idle_resp.json()["success"])

            AttachedDocumentStore.get_store().set_use_document(True)
            coord = MissingInfoCoordinator.get_coordinator()
            worker = asyncio.create_task(coord.pause_for_missing_info("12th Marks"))
            await asyncio.sleep(0.05)

            res_resp = client.post("/api/continue-missing-info", json={})
            self.assertEqual(res_resp.status_code, 200)
            self.assertTrue(res_resp.json()["success"])
            out = await worker
            self.assertIn("User entered the missing information", out)

            # Also verify behavior if user turns toggle OFF before clicking Continue
            AttachedDocumentStore.get_store().set_use_document(False)
            worker2 = asyncio.create_task(coord.pause_for_missing_info("Mother Name"))
            await asyncio.sleep(0.05)
            res_resp2 = client.post("/api/continue-missing-info", json={})
            self.assertTrue(res_resp2.json()["success"])
            out2 = await worker2
            self.assertIn("Attached Document Mode is now OFF", out2)

        asyncio.run(_test())

    def test_browser_run_stream_requires_document_when_toggle_on(self):
        async def _test():
            from starlette.requests import Request
            from core_config.auth_manager import SESSION_COOKIE_NAME, create_session_cookie_value
            from core_config.history_db import UserDatabase
            from backend.gateway import browser_agent_stream

            # Anonymous with use_document=true is refused clearly
            anon_scope = {
                "type": "http",
                "method": "GET",
                "path": "/api/run",
                "query_string": b"task=fill+form&browser_mode=isolated&use_document=true",
                "headers": [],
            }
            anon_resp = await browser_agent_stream(Request(anon_scope))
            anon_events = []
            async for chunk in anon_resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                for line in text.splitlines():
                    if line.startswith("data: "):
                        anon_events.append(json.loads(line[6:]))
            self.assertEqual(anon_events[0]["type"], "error")
            self.assertIn("sign in", anon_events[0]["text"].lower())

            # Signed-in user without uploaded doc gets missing doc error
            user = UserDatabase.create_user({
                "id": "usr_docreq_test",
                "email": "docreqtest@gmail.com",
                "name": "Doc Req",
                "auth_provider": "password",
            })
            cookie_val = create_session_cookie_value(user)
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/api/run",
                "query_string": b"task=fill+form&browser_mode=isolated&use_document=true",
                "headers": [(b"cookie", f"{SESSION_COOKIE_NAME}={cookie_val}".encode("ascii"))],
            }
            response = await browser_agent_stream(Request(scope))
            events = []
            async for chunk in response.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                for line in text.splitlines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[6:]))

            self.assertEqual(events[0]["type"], "error")
            self.assertIn("no .txt or .md document", events[0]["text"])
            self.assertEqual(events[-1]["type"], "done")

        asyncio.run(_test())

    def test_controller_tools_respect_toggle_state(self):
        default_ctrl = build_verification_controller()
        default_names = {t.name for t in default_ctrl.functions}
        self.assertIn("pause_for_human_verification", default_names)
        self.assertNotIn("read_attached_document", default_names)
        self.assertNotIn("pause_for_missing_document_info", default_names)

        doc_ctrl = build_verification_controller(include_document_tools=True)
        tool_map = {t.name: t.function for t in doc_ctrl.functions}
        self.assertIn("read_attached_document", tool_map)
        self.assertIn("pause_for_missing_document_info", tool_map)

        store = AttachedDocumentStore.get_store()
        store.set_document("details.txt", SAMPLE_USER_DOC)

        # Toggle OFF -> read_attached_document must NOT expose document content
        store.set_use_document(False)
        off_read = asyncio.run(tool_map["read_attached_document"]())
        self.assertNotIn("hygenburge", off_read)
        self.assertIn("OFF", off_read)

        off_pause = asyncio.run(tool_map["pause_for_missing_document_info"]("Phone Number"))
        self.assertIn("OFF", off_pause)

        # Toggle ON -> read_attached_document exposes file content
        store.set_use_document(True)
        on_read = asyncio.run(tool_map["read_attached_document"]())
        self.assertIn("hygenburge", on_read)
        self.assertIn("has53794h", on_read)

    def test_browser_run_stream_with_toggle_off_vs_on_and_missing_info_pause(self):
        from core_config.auth_manager import SESSION_COOKIE_NAME, create_session_cookie_value
        from core_config.history_db import UserDatabase

        test_user = UserDatabase.create_user({
            "id": "usr_docpause_test",
            "email": "docpause@gmail.com",
            "name": "Doc Pause",
            "auth_provider": "password",
        })
        user_slot = f"user:{test_user['id']}"
        cookie_hdr = [(b"cookie", f"{SESSION_COOKIE_NAME}={create_session_cookie_value(test_user)}".encode("ascii"))]

        store = AttachedDocumentStore.get_store()
        store.set_document("details.txt", SAMPLE_USER_DOC, slot_key=user_slot)
        store.set_use_document(False, slot_key=user_slot)

        captured_agent_configs = []

        class FakeOutcome:
            status = "completed"
            steps = 1
            error = None

            def final_result(self):
                return "Form completed."

            def has_errors(self):
                return False

        manager = BrowserSessionManager.obtain_manager()
        original_session = manager.active_session
        original_mode = manager.active_mode
        manager.active_session = None
        manager.active_mode = None

        async def _fake_acquire(background_operation=False, browser_mode="isolated"):
            return MagicMock()

        async def _run_off():
            class FakeAgentOff:
                def __init__(self, **kwargs):
                    captured_agent_configs.append(kwargs)

                async def run(self, **kwargs):
                    return FakeOutcome()

            with (
                patch("backend.gateway.construct_agent_llm", return_value=MagicMock()),
                patch("backend.gateway.Agent", FakeAgentOff),
                patch("backend.gateway.TaskHistoryDatabase.record_task"),
                patch.object(manager, "acquire_session", side_effect=_fake_acquire),
            ):
                from starlette.requests import Request
                from backend.gateway import browser_agent_stream

                scope = {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/run",
                    "query_string": b"task=fill+form&browser_mode=isolated&use_document=false",
                    "headers": cookie_hdr,
                }
                response = await browser_agent_stream(Request(scope))
                events = []
                async for chunk in response.body_iterator:
                    text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                    for line in text.splitlines():
                        if line.startswith("data: "):
                            events.append(json.loads(line[6:]))

                self.assertEqual(len(captured_agent_configs), 1)
                self.assertEqual(captured_agent_configs[0]["extend_system_message"], BROWSER_SPEED_DIRECTIVES)
                tool_names = {t.name for t in captured_agent_configs[0]["controller"].functions}
                self.assertNotIn("read_attached_document", tool_names)
                self.assertTrue(any(e.get("type") == "result" and e.get("success") for e in events))

        async def _run_on_with_pause():
            class FakeAgentOn:
                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    captured_agent_configs.append(kwargs)

                async def run(self, **kwargs):
                    tool_map = {t.name: t.function for t in self.kwargs["controller"].functions}
                    # Trigger missing info pause during execution
                    pause_res = await tool_map["pause_for_missing_document_info"](
                        missing_fields="Phone Number",
                        details="Form asks for Phone Number which is not in details.txt",
                    )
                    self.resume_msg = pause_res
                    return FakeOutcome()

            with (
                patch("backend.gateway.construct_agent_llm", return_value=MagicMock()),
                patch("backend.gateway.Agent", FakeAgentOn),
                patch("backend.gateway.TaskHistoryDatabase.record_task"),
                patch.object(manager, "acquire_session", side_effect=_fake_acquire),
            ):
                from starlette.requests import Request
                from backend.gateway import browser_agent_stream, continue_missing_info_action

                # Re-seed user document cleanly before toggle-ON run (consumed after each query)
                store.set_document("details.txt", SAMPLE_USER_DOC, slot_key=user_slot)
                store.set_use_document(True, slot_key=user_slot)
                scope = {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/run",
                    "query_string": b"task=fill+form&browser_mode=isolated&use_document=true",
                    "headers": cookie_hdr,
                }
                response = await browser_agent_stream(Request(scope))
                events = []

                async def _consume():
                    async for chunk in response.body_iterator:
                        text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
                        for line in text.splitlines():
                            if line.startswith("data: "):
                                evt = json.loads(line[6:])
                                events.append(evt)
                                if evt.get("type") == "missing_info_required":
                                    # User enters info in browser and clicks Continue
                                    cont_scope = {
                                        "type": "http",
                                        "method": "POST",
                                        "path": "/api/continue-missing-info",
                                        "query_string": b"",
                                        "headers": [],
                                    }
                                    cont_resp = await continue_missing_info_action(Request(cont_scope))
                                    self.assertTrue(json.loads(cont_resp.body.decode("utf-8"))["success"])

                await asyncio.wait_for(_consume(), timeout=4.0)

                on_cfg = captured_agent_configs[-1]
                self.assertIn("ATTACHED_DOCUMENT", on_cfg["extend_system_message"])
                self.assertIn("name = hygenburge", on_cfg["extend_system_message"])
                self.assertIn("pause_for_missing_document_info", on_cfg["extend_system_message"])
                tool_names = {t.name for t in on_cfg["controller"].functions}
                self.assertIn("read_attached_document", tool_names)
                self.assertIn("pause_for_missing_document_info", tool_names)

                event_types = [e.get("type") for e in events]
                self.assertIn("missing_info_required", event_types)
                self.assertIn("missing_info_completed", event_types)
                self.assertIn("result", event_types)
                self.assertEqual(event_types[-1], "done")

                missing_evt = next(e for e in events if e.get("type") == "missing_info_required")
                self.assertEqual(missing_evt["missing_fields"], "Phone Number")
                self.assertIn("I don't know this information", missing_evt["message"])

        try:
            asyncio.run(_run_off())
            asyncio.run(_run_on_with_pause())
        finally:
            manager.active_session = original_session
            manager.active_mode = original_mode

    def test_resilient_bridge_dynamic_context_hook_for_mid_run_toggle(self):
        seen_prompts = []

        class CaptureStub(TestModel):
            async def request(self, message_sequence, tuning_params, call_parameters):
                seen_prompts.append(
                    " ".join(
                        str(p.content)
                        for m in message_sequence
                        if isinstance(m, ModelRequest)
                        for p in m.parts
                    )
                )
                return ModelResponse(parts=[TextPart(content="ok")], model_name="stub")

        toggle_state = {"changed_notice": None}
        bridge = ResilientModelBridge(
            providers=[ProviderSlot(provider_id="gemini", model=CaptureStub(), model_name="gemini-stub", timeout_s=2.0)],
            dynamic_context_hook=lambda: toggle_state["changed_notice"],
        )

        m0 = ModelRequest(parts=[UserPromptPart("Initial prompt")])
        asyncio.run(bridge.request([m0], None, None))
        self.assertEqual(seen_prompts[-1], "Initial prompt")

        toggle_state["changed_notice"] = "[LIVE SETTING UPDATE: User turned ON Attached Document Mode]"
        asyncio.run(bridge.request([m0], None, None))
        self.assertIn("LIVE SETTING UPDATE", seen_prompts[-1])
        # Caller message object was not mutated
        self.assertEqual(len(m0.parts), 1)

    def test_frontend_document_upload_toggle_and_missing_info_ui(self):
        client = TestClient(build_server_app())
        html = client.get("/").text
        self.assertIn('id="documentSidebarPanel"', html)
        self.assertIn('id="documentFileInput" accept=".txt,.md"', html)
        self.assertIn('id="useAttachedDocToggle"', html)
        self.assertIn('id="missingInfoWarningCard"', html)
        self.assertIn('id="btnContinueMissingInfo"', html)

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js runtime not available for frontend document UI verification")

        script_path = os.path.join(suite_directory, "frontend", "scripts", "orchestrator_ui.js")
        node_harness = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const source = fs.readFileSync(process.argv[1], 'utf8');

function createElement(id) {
    return {
        id,
        value: '',
        checked: false,
        disabled: false,
        dataset: {},
        textContent: '',
        _innerHTML: '',
        get innerHTML() { return this._innerHTML; },
        set innerHTML(val) {
            this._innerHTML = val;
            if (val === '') this.children = [];
        },
        className: '',
        style: { display: 'none' },
        children: [],
        scrollTop: 0,
        scrollHeight: 0,
        appendChild(c) { this.children.push(c); },
        addEventListener() {},
        focus() {},
        scrollIntoView() {},
    };
}

const elements = {};
for (const id of [
    'taskDirectiveInputBox', 'backgroundModeCheckbox', 'useOpenBrowserCheckbox',
    'startExecutionButton', 'stopExecutionButton', 'liveTerminalCard',
    'summaryDisplayCard', 'summaryContentContainer', 'summaryStatusHeading',
    'humanVerificationCard', 'verificationPromptMessage', 'btnConfirmVerification',
    'missingInfoWarningCard', 'missingInfoFieldsText', 'missingInfoPromptMessage', 'btnContinueMissingInfo',
    'logsDisplaySection', 'taskHistoryContainer', 'taskHistoryList', 'chatQueryInputBox',
    'documentSidebarPanel', 'documentDropZone', 'documentFileInput', 'useAttachedDocToggle',
    'docToggleStateBadge', 'documentUploadFeedback', 'attachedDocInfoBox',
    'attachedDocFileName', 'attachedDocMeta', 'attachedDocPreview', 'documentModeStatusHint',
]) {
    elements[id] = createElement(id);
}

const streams = [];
const apiCalls = [];
class MockEventSource {
    constructor(url) { this.url = url; streams.push(this); }
    close() {}
}

let serverDocState = {
    has_document: false,
    doc_id: null,
    filename: '',
    size_bytes: 0,
    line_count: 0,
    field_count: 0,
    preview: '',
    use_document: false,
};

const sandbox = {
    console, JSON, encodeURIComponent, setTimeout, clearTimeout, Promise,
    alert(m) { throw new Error('Unexpected alert: ' + m); },
    marked: { parse: (t) => t },
    EventSource: MockEventSource,
    fetch: async (url, opts) => {
        apiCalls.push({ url, opts });
        if (url === '/api/document' && (!opts || !opts.method || opts.method === 'GET')) {
            return { ok: true, json: async () => serverDocState };
        }
        if (url === '/api/document' && opts && opts.method === 'POST') {
            const body = JSON.parse(opts.body);
            serverDocState = {
                ...serverDocState,
                success: true,
                has_document: true,
                doc_id: 'doc_test123',
                filename: body.filename,
                size_bytes: body.content.length,
                line_count: 7,
                field_count: 7,
                preview: body.content,
            };
            return { ok: true, json: async () => serverDocState };
        }
        if (url === '/api/document/toggle') {
            const body = JSON.parse(opts.body);
            serverDocState = { ...serverDocState, success: true, use_document: Boolean(body.enabled) };
            return { ok: true, json: async () => serverDocState };
        }
        if (url === '/api/continue-missing-info') {
            return { ok: true, json: async () => ({ success: true, message: 'Continue confirmed.' }) };
        }
        if (url === '/api/history') {
            return { ok: true, json: async () => ({ history: [] }) };
        }
        throw new Error('Unexpected fetch: ' + url);
    },
    document: {
        getElementById: (id) => elements[id] || null,
        createElement: (tag) => createElement(tag),
        addEventListener: () => {},
    },
};

vm.runInNewContext(source, sandbox);

(async () => {
    // 1. Reject unsupported file extension client-side without calling backend
    const badOk = await sandbox.uploadDocumentFile({
        name: 'resume.pdf',
        text: async () => 'name = hygenburge',
    });
    assert.strictEqual(badOk, false);
    assert.ok(elements.documentUploadFeedback.textContent.includes('.txt or .md'));
    assert.strictEqual(apiCalls.length, 0);

    // 2. Upload valid .txt file
    const goodOk = await sandbox.uploadDocumentFile({
        name: 'details.txt',
        text: async () => 'name = hygenburge\nage = 24\n',
    });
    assert.strictEqual(goodOk, true);
    assert.strictEqual(elements.attachedDocInfoBox.style.display, 'flex');
    assert.strictEqual(elements.attachedDocFileName.textContent, 'details.txt');
    assert.ok(elements.attachedDocPreview.textContent.includes('hygenburge'));

    // 3. With toggle OFF, run passes use_document=false and no doc_id
    elements.taskDirectiveInputBox.value = 'Fill signup form';
    sandbox.triggerBrowserWorkflow();
    assert.ok(streams[0].url.includes('use_document=false'));
    assert.ok(!streams[0].url.includes('doc_id='));

    // 4. Turn toggle ON -> run passes use_document=true and doc_id
    elements.useAttachedDocToggle.checked = true;
    await sandbox.onDocumentToggleChanged();
    assert.strictEqual(elements.docToggleStateBadge.textContent, 'ON');
    sandbox.triggerBrowserWorkflow();
    assert.ok(streams[1].url.includes('use_document=true'));
    assert.ok(streams[1].url.includes('doc_id=doc_test123'));

    // 5. Missing info warning event shows card and Continue hides it
    streams[1].onmessage({
        data: JSON.stringify({
            type: 'missing_info_required',
            missing_fields: 'Phone Number',
            details: '',
            message: "I don't know this information. Please enter it there and press Continue.",
        }),
    });
    assert.strictEqual(elements.missingInfoWarningCard.style.display, 'block');
    assert.ok(elements.missingInfoFieldsText.textContent.includes('Phone Number'));
    assert.ok(elements.missingInfoPromptMessage.innerHTML.includes("I don't know this information"));

    await sandbox.continueMissingInfo();
    assert.strictEqual(elements.missingInfoWarningCard.style.display, 'none');
    assert.ok(apiCalls.some((c) => c.url === '/api/continue-missing-info'));

    console.log('FRONTEND_DOCUMENT_CONTEXT_OK');
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run([node_bin, "-e", node_harness, script_path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Frontend document test failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("FRONTEND_DOCUMENT_CONTEXT_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
