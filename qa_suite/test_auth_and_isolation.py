import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models import Model
from starlette.testclient import TestClient

suite_directory = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if suite_directory not in sys.path:
    sys.path.insert(0, suite_directory)

from agent_core.document_context import AttachedDocumentStore
from agent_core.navigation_driver import BrowserSessionManager
from agent_core.provider_failover import ProviderSlot, ResilientModelBridge
from backend.gateway import build_server_app
from core_config.auth_manager import validate_and_normalize_email
from core_config.history_db import ChatHistoryDatabase, TaskHistoryDatabase


class _AuthTestBase(unittest.TestCase):
    def setUp(self):
        self._orig_db_path = TaskHistoryDatabase.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        TaskHistoryDatabase.DB_PATH = Path(self._tmp.name) / "auth_isolation.db"
        TaskHistoryDatabase.initialize()
        AttachedDocumentStore.get_store().reset()

    def tearDown(self):
        AttachedDocumentStore.get_store().reset()
        TaskHistoryDatabase.DB_PATH = self._orig_db_path
        self._tmp.cleanup()


class TestEmailValidationAndPasswordAuth(_AuthTestBase):
    def test_gmail_validation_typos_and_disposable_blocks(self):
        self.assertEqual(
            validate_and_normalize_email("  Alice.Smith@Gmail.com ", check_dns=False),
            "alice.smith@gmail.com",
        )
        for bad_email in (
            "",
            "no-at-symbol",
            "ab@gmail.com",          # < 6 chars Gmail username
            ".alice@gmail.com",      # leading dot
            "alice..bob@gmail.com",  # consecutive dots
            "alice@gmial.com",       # common typo
            "alice@gamil.com",       # common typo
            "alice@mailinator.com",  # disposable
            "alice@example.com",     # placeholder
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad_email!r}"):
                validate_and_normalize_email(bad_email, check_dns=False)

    def test_signup_login_missing_account_switch_and_lockout(self):
        app = build_server_app()
        client = TestClient(app)

        # Unauthenticated check
        me0 = client.get("/api/auth/me")
        self.assertEqual(me0.status_code, 200)
        self.assertFalse(me0.json()["authenticated"])

        # Login with non-existent Gmail -> 404 ACCOUNT_NOT_FOUND (UI switches to Create Account)
        missing = client.post("/api/auth/login", json={"email": "newperson@gmail.com", "password": "Password1"})
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["code"], "ACCOUNT_NOT_FOUND")

        # Create Account -> 201 + signed HttpOnly cookie
        signup = client.post(
            "/api/auth/signup",
            json={"name": "Alice Smith", "email": "alicesmith@gmail.com", "password": "Password123"},
        )
        self.assertEqual(signup.status_code, 201, signup.text)
        self.assertEqual(signup.json()["user"]["email"], "alicesmith@gmail.com")
        self.assertTrue(client.get("/api/auth/me").json()["authenticated"])

        # Duplicate email signup -> 409 EMAIL_EXISTS
        dup = client.post(
            "/api/auth/signup",
            json={"name": "Alice Again", "email": "alicesmith@gmail.com", "password": "Password123"},
        )
        self.assertEqual(dup.status_code, 409)
        self.assertEqual(dup.json()["code"], "EMAIL_EXISTS")

        # Sign out
        self.assertEqual(client.post("/api/auth/logout").status_code, 200)
        self.assertFalse(client.get("/api/auth/me").json()["authenticated"])

        # Correct password logs in cleanly
        ok_login = client.post(
            "/api/auth/login",
            json={"email": "alicesmith@gmail.com", "password": "Password123"},
        )
        self.assertEqual(ok_login.status_code, 200)
        self.assertEqual(ok_login.json()["user"]["name"], "Alice Smith")

        # Sign out and trigger brute-force lockout after 5 wrong passwords
        client.post("/api/auth/logout")
        for _ in range(4):
            bad_pw = client.post(
                "/api/auth/login",
                json={"email": "alicesmith@gmail.com", "password": "WrongPass1"},
            )
            self.assertEqual(bad_pw.status_code, 401)
            self.assertEqual(bad_pw.json()["code"], "WRONG_PASSWORD")

        locked = client.post(
            "/api/auth/login",
            json={"email": "alicesmith@gmail.com", "password": "WrongPass1"},
        )
        self.assertEqual(locked.status_code, 429)
        self.assertEqual(locked.json()["code"], "ACCOUNT_LOCKED")


class TestGoogleOAuthFlow(_AuthTestBase):
    def test_google_oauth_unconfigured_vs_real_pkce_account_chooser(self):
        client = TestClient(build_server_app())

        with patch("core_config.auth_manager.get_google_oauth_config", return_value=None):
            unconf = client.get("/api/auth/google/start?mode=redirect")
            self.assertEqual(unconf.status_code, 503)

        fake_cfg = ("test-client-id.apps.googleusercontent.com", "test-client-secret")
        with patch("core_config.auth_manager.get_google_oauth_config", return_value=fake_cfg):
            start_resp = client.get("/api/auth/google/start?mode=popup", follow_redirects=False)
            self.assertEqual(start_resp.status_code, 302)
            location = start_resp.headers["location"]
            self.assertTrue(location.startswith("https://accounts.google.com/o/oauth2/v2/auth?"))
            q = parse_qs(urlparse(location).query)
            self.assertEqual(q["prompt"], ["select_account"])
            self.assertEqual(q["code_challenge_method"], ["S256"])
            self.assertIn("openid", q["scope"][0])
            state_val = q["state"][0]

            # State CSRF mismatch fails cleanly without disturbing valid browser session cookies
            bad_client = TestClient(build_server_app())
            bad_cb = bad_client.get("/api/auth/google/callback?code=abc&state=wrong-state")
            self.assertEqual(bad_cb.status_code, 400)

            # Valid callback exchanges code server-side, verifies id_token, sets session cookie
            class FakeResp:
                def __init__(self, status_code, payload):
                    self.status_code = status_code
                    self._payload = payload

                def json(self):
                    return self._payload

            class FakeAsyncHttp:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def post(self, url, data=None):
                    self.posted_data = data
                    return FakeResp(200, {"id_token": "fake.id.token", "access_token": "fake.access"})

                async def get(self, url, params=None, headers=None):
                    return FakeResp(
                        200,
                        {
                            "aud": fake_cfg[0],
                            "sub": "google-sub-999",
                            "email": "googler@gmail.com",
                            "email_verified": "true",
                            "name": "Google User",
                            "picture": "https://lh3.googleusercontent.com/avatar.png",
                        },
                    )

            with patch("core_config.auth_manager.httpx.AsyncClient", return_value=FakeAsyncHttp()):
                cb_resp = client.get(f"/api/auth/google/callback?code=valid-code&state={state_val}")
            self.assertEqual(cb_resp.status_code, 200)
            self.assertIn("WEB_AGENT_AUTH_SUCCESS", cb_resp.text)

            me = client.get("/api/auth/me").json()
            self.assertTrue(me["authenticated"])
            self.assertEqual(me["user"]["email"], "googler@gmail.com")
            self.assertEqual(me["user"]["auth_provider"], "google")

            # Password login against Google-only account returns 409 GOOGLE_ACCOUNT_ONLY (no takeover)
            client2 = TestClient(build_server_app())
            pw_try = client2.post(
                "/api/auth/login",
                json={"email": "googler@gmail.com", "password": "AnyPassword1"},
            )
            self.assertEqual(pw_try.status_code, 409)
            self.assertEqual(pw_try.json()["code"], "GOOGLE_ACCOUNT_ONLY")


class TestIsolationAnonymousEphemeralDocAndTop10(_AuthTestBase):
    def test_multi_user_isolation_and_anonymous_no_history_or_docs(self):
        app = build_server_app()
        anon = TestClient(app)
        user_a = TestClient(app)
        user_b = TestClient(app)

        # Anonymous user CAN ask AI Chat question, but DB does NOT save it and cannot upload docs
        with patch("backend.gateway.execute_dialogue_query", AsyncMock(return_value="Sky is blue.")):
            chat_anon = anon.post("/api/chat", json={"message": "Why is sky blue?"})
        self.assertEqual(chat_anon.status_code, 200)
        self.assertFalse(chat_anon.json()["saved_to_history"])
        self.assertEqual(anon.get("/api/chat/history").json()["messages"], [])
        self.assertEqual(anon.get("/api/history").json()["history"], [])
        self.assertEqual(anon.post("/api/document", json={"filename": "a.txt", "content": "secret = 1"}).status_code, 401)

        # Create User A and User B
        self.assertEqual(
            user_a.post("/api/auth/signup", json={"name": "User A", "email": "useralpha1@gmail.com", "password": "Password1"}).status_code,
            201,
        )
        self.assertEqual(
            user_b.post("/api/auth/signup", json={"name": "User B", "email": "userbeta22@gmail.com", "password": "Password1"}).status_code,
            201,
        )

        # User A records task + chat + document -> User B sees none of User A's data
        user_a.post("/api/history", json={"task": "Alice private task", "succeeded": True})
        user_a.post("/api/document", json={"filename": "alice.txt", "content": "ssn = 111-11"})
        with patch("backend.gateway.execute_dialogue_query", AsyncMock(return_value="Hello Alice!")):
            # Disable doc before chat or verify doc gets consumed separately
            user_a.delete("/api/document")
            user_a.post("/api/chat", json={"message": "Alice private question"})

        self.assertEqual(len(user_a.get("/api/history").json()["history"]), 1)
        self.assertEqual(user_b.get("/api/history").json()["history"], [])
        self.assertEqual(len(user_a.get("/api/chat/history").json()["messages"]), 2)
        self.assertEqual(user_b.get("/api/chat/history").json()["messages"], [])

        # Upload different documents per user simultaneously without overwriting each other
        up_a = user_a.post("/api/document", json={"filename": "alice_cv.txt", "content": "name = Alice"})
        up_b = user_b.post("/api/document", json={"filename": "bob_cv.txt", "content": "name = Bob"})
        self.assertEqual(up_a.json()["filename"], "alice_cv.txt")
        self.assertEqual(up_b.json()["filename"], "bob_cv.txt")
        self.assertEqual(user_a.get("/api/document").json()["filename"], "alice_cv.txt")
        self.assertEqual(user_b.get("/api/document").json()["filename"], "bob_cv.txt")

    def test_document_permanently_deleted_after_query_success_or_failure(self):
        app = build_server_app()
        client = TestClient(app)
        self.assertEqual(
            client.post("/api/auth/signup", json={"name": "Ephemeral", "email": "ephemuser@gmail.com", "password": "Password1"}).status_code,
            201,
        )
        uid = client.get("/api/auth/me").json()["user"]["id"]
        slot_key = f"user:{uid}"

        # 1. Chat query succeeds -> document permanently deleted from memory & Supabase delete called
        client.post("/api/document", json={"filename": "secret1.txt", "content": "key = val1"})
        client.post("/api/document/toggle", json={"enabled": True})
        with patch("backend.gateway.execute_dialogue_query", AsyncMock(return_value="Answered!")):
            chat_ok = client.post("/api/chat", json={"message": "Read my doc"})
        self.assertEqual(chat_ok.status_code, 200)
        self.assertTrue(chat_ok.json()["document_consumed"])
        self.assertFalse(client.get("/api/document").json()["has_document"])
        self.assertIsNone(AttachedDocumentStore.get_store().get_document_snapshot(slot_key=slot_key))

        # 2. Chat query FAILS -> document STILL permanently deleted from DB
        client.post("/api/document", json={"filename": "secret2.txt", "content": "key = val2"})
        client.post("/api/document/toggle", json={"enabled": True})
        with patch("backend.gateway.execute_dialogue_query", AsyncMock(side_effect=RuntimeError("AI outage"))):
            chat_fail = client.post("/api/chat", json={"message": "Try again"})
        self.assertEqual(chat_fail.status_code, 500)
        self.assertTrue(chat_fail.json()["document_consumed"])
        self.assertFalse(client.get("/api/document").json()["has_document"])

        # 3. Extension planner finishes (even succeeded=False) -> deletes document permanently
        client.post("/api/document", json={"filename": "secret3.txt", "content": "key = val3"})
        client.post("/api/document/toggle", json={"enabled": True})
        dummy_model = MagicMock(spec=Model)
        dummy_model.model_name = "gemini-3.5-flash"
        dummy_model.system = "google"
        bridge = ResilientModelBridge(
            providers=[ProviderSlot(provider_id="gemini", model=dummy_model, model_name="gemini-3.5-flash", label="Google Gemini")],
        )

        async def _fake_finish(seq, tuning, params):
            return ModelResponse(
                parts=[TextPart(content=json.dumps({"thought": "Failed cleanly", "actions": [{"type": "finish", "succeeded": False, "result": "Site down"}]}))]
            )

        bridge.request = _fake_finish
        with patch("agent_core.extension_planner.construct_agent_llm", return_value=bridge):
            ext_res = client.post(
                "/api/extension/step",
                json={
                    "task": "Fill form",
                    "step": 1,
                    "observation": {"url": "https://example.org", "title": "Form", "inputs": [], "items": []},
                    "document": {"enabled": True, "name": "secret3.txt"},
                },
            )
        self.assertEqual(ext_res.status_code, 200)
        self.assertTrue(ext_res.json()["document_consumed"])
        self.assertFalse(client.get("/api/document").json()["has_document"])

        # 4. Browser SSE /api/run deletes document permanently after completion/failure & emits document_consumed
        client.post("/api/document", json={"filename": "secret4.txt", "content": "key = val4"})
        client.post("/api/document/toggle", json={"enabled": True})
        mgr = BrowserSessionManager.obtain_manager()
        with (
            patch("backend.gateway.construct_agent_llm", return_value=MagicMock()),
            patch("backend.gateway.Agent", side_effect=RuntimeError("Browser crash")),
            patch.object(mgr, "acquire_session", AsyncMock(return_value=MagicMock())),
        ):
            sse_res = client.get("/api/run?task=test+fail&browser_mode=isolated&use_document=true")
        self.assertEqual(sse_res.status_code, 200)
        self.assertIn("document_consumed", sse_res.text)
        self.assertFalse(client.get("/api/document").json()["has_document"])

    def test_top_10_history_and_chat_prune_11th_message_permanently(self):
        app = build_server_app()
        client = TestClient(app)
        self.assertEqual(
            client.post("/api/auth/signup", json={"name": "Pruner", "email": "pruner123@gmail.com", "password": "Password1"}).status_code,
            201,
        )
        uid = client.get("/api/auth/me").json()["user"]["id"]

        # Record 14 tasks -> only top 10 remain in DB (11th-14th deleted permanently)
        for i in range(1, 15):
            client.post("/api/history", json={"task": f"Task #{i}", "succeeded": True})
        hist = client.get("/api/history").json()["history"]
        self.assertEqual(len(hist), 10)
        self.assertEqual(hist[0]["task"], "Task #14")
        self.assertEqual(hist[-1]["task"], "Task #5")

        # Record 13 individual chat messages (6.5 turns -> 13 rows) -> only top 10 remain
        for i in range(1, 14):
            ChatHistoryDatabase.record_message(user_id=uid, role="user", message=f"Msg #{i}")
        msgs = client.get("/api/chat/history").json()["messages"]
        self.assertEqual(len(msgs), 10)
        self.assertEqual(msgs[0]["text"], "Msg #4")
        self.assertEqual(msgs[-1]["text"], "Msg #13")

        with contextlib.closing(TaskHistoryDatabase._get_connection()) as conn:
            t_cnt = conn.execute("SELECT COUNT(*) FROM task_history WHERE user_id = ?", (uid,)).fetchone()[0]
            c_cnt = conn.execute("SELECT COUNT(*) FROM chat_history WHERE user_id = ?", (uid,)).fetchone()[0]
            self.assertEqual(t_cnt, 10)
            self.assertEqual(c_cnt, 10)
            self.assertIsNone(conn.execute("SELECT id FROM chat_history WHERE message = 'Msg #1'").fetchone())


class TestFrontendAuthAndIsolationUI(unittest.TestCase):
    def test_frontend_auth_gating_login_to_signup_switch_and_doc_lock(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("Node.js not available")

        html = (Path(suite_directory) / "frontend" / "index.html").read_text(encoding="utf-8")
        for req_id in ("authHeaderArea", "btnOpenAuthModal", "authModal", "btnContinueWithGoogle", "authLoginPanel", "authSignupPanel", "documentAuthLockBox"):
            self.assertIn(f'id="{req_id}"', html)

        node_script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const src = fs.readFileSync(path.join(process.cwd(), 'frontend/scripts/orchestrator_ui.js'), 'utf8');
const elements = {};
function makeEl(id) {
  return {
    id,
    value: '',
    type: id.includes('Password') ? 'password' : 'text',
    textContent: '',
    innerHTML: '',
    className: '',
    title: '',
    src: '',
    checked: false,
    disabled: false,
    style: { display: (id.includes('Modal') || id === 'authHeaderArea' || id === 'authUserPill' || id === 'documentAuthLockBox' ? 'none' : '') },
    dataset: {},
    children: [],
    scrollHeight: 0,
    scrollTop: 0,
    focus() {},
    scrollIntoView() {},
    addEventListener() {},
    appendChild(c) { this.children.push(c); },
    classList: { add() {}, remove() {}, toggle() {} },
  };
}
[
  'authHeaderArea', 'btnOpenAuthModal', 'authUserPill', 'authUserAvatar',
  'authUserInitial', 'authUserNameLabel', 'btnContinueWithGoogle', 'authModal',
  'authTabLogin', 'authTabSignup', 'authLoginPanel', 'authSignupPanel',
  'authModalHeading', 'authFeedbackBox', 'authLoginEmail', 'authLoginPassword',
  'btnSubmitLogin', 'authSignupName', 'authSignupEmail', 'authSignupPassword',
  'btnSubmitSignup', 'documentAuthLockBox', 'documentDropZone', 'useAttachedDocToggle',
  'docToggleStateBadge', 'attachedDocInfoBox', 'attachedDocFileName',
  'attachedDocMeta', 'attachedDocPreview', 'documentModeStatusHint',
  'documentUploadFeedback', 'documentFileInput', 'cloudPermissionsModal',
  'unsupportedBrowserModal', 'unsupportedBrowserBanner', 'navBrowserBadge',
  'browserIdentityPill', 'browserIdentityDot', 'browserIdentityText',
  'useOpenBrowserCheckbox', 'openBrowserSetupNotice', 'startExecutionButton',
  'taskHistoryContainer', 'taskHistoryList', 'chatThreadDisplay', 'toastContainer',
].forEach((id) => { elements[id] = makeEl(id); });

let fetchResponder = async () => ({ ok: true, status: 200, json: async () => ({}) });
const win = {
  location: { hostname: 'web-agent-five.vercel.app', origin: 'https://web-agent-five.vercel.app', protocol: 'https:', href: 'https://web-agent-five.vercel.app/', search: '' },
  addEventListener: () => {},
  postMessage: () => {},
};
const ctx = {
  window: win,
  document: {
    getElementById: (id) => elements[id] || null,
    createElement: (tag) => makeEl(tag),
    addEventListener: () => {},
  },
  navigator: { userAgent: 'Mozilla/5.0 Edg/131.0.0.0' },
  fetch: (url, opts) => fetchResponder(url, opts),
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
vm.createContext(ctx);
vm.runInContext(src, ctx);

(async () => {
  // 1. Before permissions acknowledged on Vercel, top Login/Create Account stays hidden
  ctx.syncAuthUi();
  assert.strictEqual(elements.authHeaderArea.style.display, 'none');

  // 2. Fetch auth session unauthenticated -> Document upload locks cleanly
  fetchResponder = async (url) => {
    if (url === '/api/auth/me') return { ok: true, status: 200, json: async () => ({ authenticated: false, user: null, google_oauth_enabled: true }) };
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await ctx.fetchAuthSession();
  assert.strictEqual(elements.documentAuthLockBox.style.display, 'flex');
  assert.strictEqual(elements.useAttachedDocToggle.disabled, true);

  // 3. After closing permissions modal cleanly -> Login / Create Account appears in top header
  ctx.closeCloudPermissionsModal(true);
  assert.strictEqual(elements.authHeaderArea.style.display, 'flex');
  assert.strictEqual(elements.btnOpenAuthModal.style.display, 'inline-flex');

  // 4. Sign in returning 404 ACCOUNT_NOT_FOUND switches automatically to Create Account pre-filled
  ctx.openAuthModal('login');
  elements.authLoginEmail.value = 'brandnew@gmail.com';
  elements.authLoginPassword.value = 'SecretPass1';
  fetchResponder = async (url) => {
    if (url === '/api/auth/login') return { ok: false, status: 404, json: async () => ({ code: 'ACCOUNT_NOT_FOUND', error: 'No account found' }) };
    return { ok: true, status: 200, json: async () => ({}) };
  };
  await ctx.submitAuthLogin();
  assert.strictEqual(elements.authSignupPanel.style.display, 'flex');
  assert.strictEqual(elements.authSignupEmail.value, 'brandnew@gmail.com');
  assert.strictEqual(elements.authSignupPassword.value, 'SecretPass1');

  // 5. Completing signup logs in, unlocks docs, shows user pill
  fetchResponder = async (url) => {
    if (url === '/api/auth/signup') return { ok: true, status: 201, json: async () => ({ status: 'ok', user: { id: 'usr_1', name: 'Brand New', email: 'brandnew@gmail.com' } }) };
    if (url === '/api/history') return { ok: true, status: 200, json: async () => ({ history: [{ task: 'User 1 task', succeeded: true }] }) };
    if (url === '/api/document') return { ok: true, status: 200, json: async () => ({ has_document: false, use_document: false }) };
    if (url === '/api/chat/history') return { ok: true, status: 200, json: async () => ({ messages: [{ role: 'user', text: 'Saved hi' }] }) };
    return { ok: true, status: 200, json: async () => ({}) };
  };
  elements.authSignupName.value = 'Brand New';
  await ctx.submitAuthSignup();
  assert.strictEqual(elements.authUserPill.style.display, 'inline-flex');
  assert.strictEqual(elements.authUserNameLabel.textContent, 'Brand New');
  assert.strictEqual(elements.documentAuthLockBox.style.display, 'none');
  assert.strictEqual(elements.useAttachedDocToggle.disabled, false);

  console.log('UI_AUTH_ISOLATION_OK');
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run([node_bin, "-e", node_script], cwd=suite_directory, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("UI_AUTH_ISOLATION_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
