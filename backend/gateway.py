import asyncio
import html
import inspect
import io
import json
import logging
import os
import shutil
import threading
import time
import webbrowser
import zipfile
from pathlib import Path
from typing import Any, Optional

import uvicorn
from starlette.applications import Starlette
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from core_config.environment_loader import (
    ConfigRegistry,
    VaultManager,
    configure_serverless_runtime_dirs,
    is_serverless_environment,
)
from core_config.history_db import ChatHistoryDatabase, TaskHistoryDatabase, UserApiKeyDatabase
from core_config.supabase_store import SupabaseStore
from core_config.auth_manager import (
    OAUTH_STATE_COOKIE_NAME,
    OAUTH_STATE_MAX_AGE_S,
    build_google_oauth_start_params,
    clear_session_cookie,
    complete_google_oauth_callback,
    is_google_oauth_configured,
    is_https_request,
    login_with_email_password,
    resolve_user_from_request,
    set_session_cookie,
    signup_with_email_password,
)
from agent_core.stream_collector import ConsoleLogCollector
from agent_core.provider_failover import (
    ResilientModelBridge,
    construct_agent_llm,
    analyze_provider_exception,
    execute_dialogue_query,
)
from agent_core.extension_planner import plan_extension_step
from agent_core.document_context import (
    AttachedDocumentStore,
    MissingInfoCoordinator,
    build_document_guided_directives,
    format_attached_document_block,
    slot_key_for_user,
)
from agent_core.navigation_driver import (
    BrowserSessionManager,
    BROWSER_SPEED_DIRECTIVES,
    HumanVerificationCoordinator,
    TaskExecutionCoordinator,
    build_verification_controller,
    detect_open_browser_debugging,
    ensure_attached_working_tab,
    ensure_browser_debugging_ready,
    ensure_edge_debugging_ready,
    format_browser_connection_guidance,
    get_browser_spec,
    normalize_browser_mode,
    open_browser_inspect_page,
    open_edge_inspect_page,
    prepare_agent_workspace,
    resolve_browser_id,
    task_requires_logged_in_session,
)
from browser_use import Agent

service_logger = logging.getLogger("web_agent.gateway")


async def _read_json_dict(incoming_call) -> dict[str, Any]:
    try:
        payload = await incoming_call.json()
    except Exception as exc:
        raise ValueError(f"Invalid JSON request body: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return payload


def _parse_bool_flag(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


async def render_main_interface(incoming_call):
    index_document = ConfigRegistry.ui_directory / "index.html"
    if not index_document.exists():
        return HTMLResponse("<h3>Web Frontend not found.</h3>", status_code=404)
    return FileResponse(
        index_document,
        media_type="text/html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


async def serve_brand_mark(incoming_call):
    emblem_file = ConfigRegistry.ui_directory / "media" / "brand_mark.png"
    if emblem_file.exists():
        return FileResponse(emblem_file, media_type="image/png")
    return HTMLResponse(status_code=404)


async def render_live_loading_page(incoming_call):
    html = (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<title>Web Agent — Live Browser</title>"
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#080a0f;color:#f1f5f9;font-family:Inter,system-ui,sans-serif;}"
        ".box{max-width:440px;text-align:center;padding:32px;border-radius:16px;"
        "background:#0e121b;border:1px solid rgba(255,255,255,0.12);}"
        ".spin{width:34px;height:34px;margin:0 auto 18px;border:3px solid rgba(56,189,248,0.2);"
        "border-top-color:#38bdf8;border-radius:50%;animation:s 0.9s linear infinite;}"
        "@keyframes s{to{transform:rotate(360deg);}}h2{margin:0 0 10px;font-size:18px;}"
        "p{margin:0;color:#94a3b8;font-size:14px;line-height:1.5;}</style></head>"
        "<body><div class=\"box\"><div class=\"spin\"></div><h2>Launching Cloud Browser Tab...</h2>"
        "<p>Please wait a few seconds while the AI agent starts your live browser session.</p></div></body></html>"
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


async def get_keys_action(incoming_call):
    ConfigRegistry.sync_environment()
    raw_keys = {
        "openrouter": ConfigRegistry.lookup_secret("OPENROUTER_API_KEY") or "",
        "gemini": ConfigRegistry.lookup_secret("GOOGLE_API_KEY", "GEMINI_API_KEY") or "",
        "groq": ConfigRegistry.lookup_secret("GROQ_API_KEY") or "",
        "openai": ConfigRegistry.lookup_secret("OPENAI_API_KEY") or "",
        "anthropic": ConfigRegistry.lookup_secret("ANTHROPIC_API_KEY") or "",
    }
    configured = {k: bool(v) for k, v in raw_keys.items()}
    serverless = is_serverless_environment()
    expose_on_serverless = _parse_bool_flag(os.getenv("ALLOW_PUBLIC_KEY_READ"), default=False)
    if serverless and not expose_on_serverless:
        returned_keys = {k: "" for k in raw_keys}
    else:
        returned_keys = dict(raw_keys)
    return JSONResponse({
        **returned_keys,
        "configured": configured,
        "serverless": serverless,
    })


async def auth_me_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    return JSONResponse(
        {
            "authenticated": bool(user),
            "user": user,
            "google_oauth_enabled": is_google_oauth_configured(),
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


async def auth_signup_action(incoming_call):
    try:
        body = await _read_json_dict(incoming_call)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=400)

    try:
        result, status_code = signup_with_email_password(
            name=str(body.get("name") or ""),
            email=str(body.get("email") or ""),
            password=str(body.get("password") or ""),
        )
    except ValueError as val_err:
        return JSONResponse({"status": "error", "code": "VALIDATION_ERROR", "error": str(val_err)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=500)

    response = JSONResponse(result, status_code=status_code)
    if result.get("status") == "ok" and isinstance(result.get("user"), dict):
        set_session_cookie(response, incoming_call, result["user"])
    return response


async def auth_login_action(incoming_call):
    try:
        body = await _read_json_dict(incoming_call)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=400)

    try:
        result, status_code = login_with_email_password(
            email=str(body.get("email") or ""),
            password=str(body.get("password") or ""),
        )
    except ValueError as val_err:
        return JSONResponse({"status": "error", "code": "VALIDATION_ERROR", "error": str(val_err)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=500)

    response = JSONResponse(result, status_code=status_code)
    if result.get("status") == "ok" and isinstance(result.get("user"), dict):
        set_session_cookie(response, incoming_call, result["user"])
    return response


async def auth_logout_action(incoming_call):
    response = JSONResponse({"status": "ok", "authenticated": False})
    clear_session_cookie(response, incoming_call)
    return response


async def auth_google_start_action(incoming_call):
    mode = str(incoming_call.query_params.get("mode") or "popup").strip().lower()
    try:
        auth_url, state_cookie = build_google_oauth_start_params(incoming_call, mode=mode)
    except RuntimeError as cfg_err:
        err_msg = json.dumps(str(cfg_err))
        if mode == "popup":
            escaped_err = html.escape(str(cfg_err))
            html_body = (
                "<!DOCTYPE html><html><body style='background:#0b0f19;color:#f1f5f9;font-family:sans-serif;padding:24px;'>"
                f"<p>{escaped_err}</p>"
                "<script>try{if(window.opener){window.opener.postMessage({type:'WEB_AGENT_AUTH_ERROR',error:"
                + err_msg
                + "},window.location.origin);}setTimeout(()=>window.close(),1500);}catch(e){}</script>"
                "</body></html>"
            )
            return HTMLResponse(html_body, status_code=503)
        return JSONResponse({"status": "error", "error": str(cfg_err)}, status_code=503)

    resp = RedirectResponse(url=auth_url, status_code=302)
    resp.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=state_cookie,
        max_age=OAUTH_STATE_MAX_AGE_S,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_https_request(incoming_call),
    )
    return resp


async def auth_google_callback_action(incoming_call):
    try:
        user, mode = await complete_google_oauth_callback(incoming_call)
    except Exception as exc:
        err_text = str(exc)
        err_json = json.dumps(err_text)
        html = (
            "<!DOCTYPE html><html><body style='background:#0b0f19;color:#f8fafc;font-family:Inter,system-ui,sans-serif;padding:28px;text-align:center;'>"
            "<h3>Google Sign-In Failed</h3>"
            "<p id='msg' style='color:#fca5a5;'></p>"
            "<script>document.getElementById('msg').textContent=" + err_json + ";"
            "try{if(window.opener){window.opener.postMessage({type:'WEB_AGENT_AUTH_ERROR',error:"
            + err_json
            + "},window.location.origin);setTimeout(()=>window.close(),1400);}}catch(e){}</script>"
            "<p><a href='/' style='color:#38bdf8;'>Return to Web Agent</a></p>"
            "</body></html>"
        )
        resp = HTMLResponse(html, status_code=400)
        resp.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/")
        return resp

    if mode == "redirect":
        resp = RedirectResponse(url="/?auth=success", status_code=302)
        resp.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/")
        set_session_cookie(resp, incoming_call, user)
        return resp

    user_json = json.dumps(user)
    html = (
        "<!DOCTYPE html><html><body style='background:#0b0f19;color:#f8fafc;font-family:Inter,system-ui,sans-serif;padding:28px;text-align:center;'>"
        "<h3>Signed in cleanly</h3><p>Returning to Web Agent...</p>"
        "<script>try{if(window.opener){window.opener.postMessage({type:'WEB_AGENT_AUTH_SUCCESS',user:"
        + user_json
        + "},window.location.origin);window.close();}else{window.location.href='/';}}catch(e){window.location.href='/';}</script>"
        "</body></html>"
    )
    resp = HTMLResponse(html, status_code=200)
    resp.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/")
    set_session_cookie(resp, incoming_call, user)
    return resp


async def get_task_history_action(incoming_call):
    try:
        user = resolve_user_from_request(incoming_call)
        if not user:
            return JSONResponse(
                {"history": [], "auth_required": True},
                headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
            )
        history_records = TaskHistoryDatabase.get_recent_tasks(limit=10, user_id=user["id"])
        return JSONResponse(
            {"history": history_records, "auth_required": False},
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )
    except Exception as caught_fault:
        return JSONResponse({"error": str(caught_fault), "history": []}, status_code=500)


async def record_task_history_action(incoming_call):
    try:
        payload_dict = await _read_json_dict(incoming_call)
        user = resolve_user_from_request(incoming_call)
        if not user:
            return JSONResponse({"success": False, "auth_required": True, "history": []})
        task_str = str(payload_dict.get("task") or "").strip()
        is_success = _parse_bool_flag(payload_dict.get("succeeded"), default=False)
        if task_str:
            TaskHistoryDatabase.record_task(task_str, is_success, user_id=user["id"])
        history_records = TaskHistoryDatabase.get_recent_tasks(limit=10, user_id=user["id"])
        return JSONResponse({"success": True, "history": history_records})
    except ValueError as validation_err:
        return JSONResponse({"error": str(validation_err)}, status_code=400)
    except Exception as caught_fault:
        return JSONResponse({"error": str(caught_fault)}, status_code=500)


async def get_chat_history_action(incoming_call):
    try:
        user = resolve_user_from_request(incoming_call)
        if not user:
            return JSONResponse(
                {"messages": [], "auth_required": True},
                headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
            )
        messages = ChatHistoryDatabase.get_recent_messages(user_id=user["id"], limit=10)
        return JSONResponse(
            {"messages": messages, "auth_required": False},
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )
    except Exception as caught_fault:
        return JSONResponse({"error": str(caught_fault), "messages": []}, status_code=500)


async def delete_chat_history_action(incoming_call):
    try:
        user = resolve_user_from_request(incoming_call)
        if not user:
            return JSONResponse({"success": False, "auth_required": True}, status_code=401)
        ChatHistoryDatabase.clear_user_history(user_id=user["id"])
        return JSONResponse({"success": True, "messages": []})
    except Exception as caught_fault:
        return JSONResponse({"success": False, "error": str(caught_fault)}, status_code=500)


def _extract_provider_error_text(exc: Exception) -> str:
    err_msg = str(exc)
    if hasattr(exc, "message") and exc.message:
        err_msg = str(exc.message)
    elif hasattr(exc, "body") and isinstance(exc.body, dict) and "error" in exc.body:
        err = exc.body["error"]
        if isinstance(err, dict) and "message" in err:
            err_msg = err["message"]
        else:
            err_msg = str(err)
    elif "message': '" in err_msg:
        try:
            start = err_msg.index("message': '") + len("message': '")
            end = err_msg.index("'", start)
            err_msg = err_msg[start:end]
        except Exception:
            pass
    return err_msg


async def _probe_provider_key(provider_name: str, key_val: str) -> dict[str, Any]:
    if not key_val:
        return {"success": False, "error": "Please enter an API key to test."}

    def _run_probe() -> dict[str, Any]:
        if provider_name == "openrouter":
            import openai
            client = openai.OpenAI(base_url="https://openrouter.ai/api/v1", api_key=key_val, timeout=12.0)
            client.models.list()
            return {"success": True, "message": "api test success"}

        if provider_name == "gemini":
            from google import genai
            client = genai.Client(api_key=key_val)
            client.models.generate_content(model="gemini-flash-lite-latest", contents="hi")
            return {"success": True, "message": "api test success"}

        if provider_name == "groq":
            import openai
            client = openai.OpenAI(base_url="https://api.groq.com/openai/v1", api_key=key_val, timeout=12.0)
            client.models.list()
            return {"success": True, "message": "api test success"}

        if provider_name == "openai":
            import openai
            client = openai.OpenAI(api_key=key_val, timeout=12.0)
            client.models.list()
            return {"success": True, "message": "api test success"}

        if provider_name == "anthropic":
            import anthropic
            client = anthropic.Anthropic(api_key=key_val, timeout=12.0)
            client.models.list()
            return {"success": True, "message": "api test success"}

        return {"success": False, "error": f"Unknown provider: {provider_name}"}

    try:
        return await asyncio.wait_for(asyncio.to_thread(_run_probe), timeout=15.0)
    except asyncio.TimeoutError:
        return {"success": False, "error": "API validation timed out after 15s."}
    except Exception as exc:
        return {"success": False, "error": _extract_provider_error_text(exc)}


async def test_key_action(incoming_call):
    try:
        payload_dict = await _read_json_dict(incoming_call)
        provider_name = str(payload_dict.get("provider") or "").strip().lower()
        key_val = str(payload_dict.get("key") or "").strip()
        probe_result = await _probe_provider_key(provider_name, key_val)
        return JSONResponse(probe_result, status_code=200)
    except ValueError as validation_err:
        return JSONResponse({"success": False, "error": str(validation_err)}, status_code=200)
    except Exception as exc:
        return JSONResponse({"success": False, "error": _extract_provider_error_text(exc)}, status_code=200)


async def get_user_keys_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {
                **UserApiKeyDatabase.get_user_state(""),
                "auth_required": True,
            },
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )
    try:
        state = await asyncio.to_thread(UserApiKeyDatabase.get_user_state, user["id"])
        return JSONResponse(
            {**state, "auth_required": False},
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )
    except Exception as exc:
        return JSONResponse({"error": str(exc), "authenticated": True, "keys": []}, status_code=500)


async def add_user_key_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {"success": False, "auth_required": True, "error": "Please sign in or create an account to save your API keys."},
            status_code=401,
        )
    try:
        body = await _read_json_dict(incoming_call)
        provider = str(body.get("provider") or "").strip().lower()
        raw_key = str(body.get("key") or "").strip()
        state = await asyncio.to_thread(
            UserApiKeyDatabase.add_key,
            user_id=user["id"],
            provider=provider,
            raw_key=raw_key,
        )
        return JSONResponse({"success": True, **state})
    except ValueError as val_err:
        return JSONResponse({"success": False, "error": str(val_err)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=500)


async def delete_user_key_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {"success": False, "auth_required": True, "error": "Please sign in to manage your API keys."},
            status_code=401,
        )
    raw_id = incoming_call.path_params.get("key_id") or incoming_call.query_params.get("id")
    if raw_id is None:
        try:
            body = await incoming_call.json()
            if isinstance(body, dict):
                raw_id = body.get("id")
        except Exception:
            raw_id = None
    try:
        key_id = int(str(raw_id).strip())
    except (TypeError, ValueError):
        return JSONResponse({"success": False, "error": "Valid API key id is required."}, status_code=400)

    try:
        state = await asyncio.to_thread(
            UserApiKeyDatabase.delete_key,
            user_id=user["id"],
            key_id=key_id,
        )
        if not state.get("deleted"):
            return JSONResponse({"success": False, "error": "API key not found for this account."}, status_code=404)
        return JSONResponse({"success": True, **state})
    except Exception as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=500)


async def toggle_user_keys_mode_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {"success": False, "auth_required": True, "error": "Please sign in or create an account to use your own API keys."},
            status_code=401,
        )
    try:
        body = await _read_json_dict(incoming_call)
        enabled = _parse_bool_flag(body.get("enabled"), default=False)
        state = await asyncio.to_thread(
            UserApiKeyDatabase.set_use_own_api,
            user_id=user["id"],
            enabled=enabled,
        )
        return JSONResponse({"success": True, **state})
    except ValueError as val_err:
        return JSONResponse({"success": False, "error": str(val_err)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=500)


async def test_saved_user_key_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {"success": False, "auth_required": True, "error": "Please sign in to test saved API keys."},
            status_code=401,
        )
    try:
        body = await _read_json_dict(incoming_call)
        key_id = int(str(body.get("id") or "").strip())
    except (TypeError, ValueError):
        return JSONResponse({"success": False, "error": "Valid API key id is required."}, status_code=400)

    try:
        record = await asyncio.to_thread(
            UserApiKeyDatabase.get_decrypted_key_by_id,
            user_id=user["id"],
            key_id=key_id,
        )
        if not record:
            return JSONResponse({"success": False, "error": "API key not found for this account."}, status_code=404)
        probe_result = await _probe_provider_key(record["provider"], record["key"])
        return JSONResponse(probe_result, status_code=200)
    except Exception as exc:
        return JSONResponse({"success": False, "error": _extract_provider_error_text(exc)}, status_code=200)


async def save_token_action(incoming_call):
    try:
        payload_dict = await _read_json_dict(incoming_call)
        raw_token_entry = str(payload_dict.get("key") or "").strip()
        provider_name = str(payload_dict.get("provider") or "").strip().lower()

        if not raw_token_entry:
            return JSONResponse({"error": "Empty credential provided"}, status_code=400)

        if provider_name:
            is_stored, vendor_title, outcome_memo = VaultManager.set_provider_secret(provider_name, raw_token_entry)
        else:
            is_stored, vendor_title, outcome_memo = VaultManager.store_secret_token(raw_token_entry)

        if not is_stored:
            return JSONResponse({"error": outcome_memo}, status_code=400)

        return JSONResponse({"success": True, "provider": vendor_title, "message": outcome_memo})
    except ValueError as validation_err:
        return JSONResponse({"error": str(validation_err)}, status_code=400)
    except Exception as caught_fault:
        return JSONResponse({"error": str(caught_fault)}, status_code=500)


async def dialogue_turn_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    user_id = user["id"] if user else None
    doc_slot_key = slot_key_for_user(user_id)
    doc_store = AttachedDocumentStore.get_store()
    doc_consumed = False

    try:
        payload_dict = await _read_json_dict(incoming_call)
        client_question = str(payload_dict.get("message") or "").strip()
        raw_history = payload_dict.get("history", [])
        prior_messages = raw_history if isinstance(raw_history, list) else []
        attached_findings = str(payload_dict.get("context") or "").strip()
        chat_mode = "normal" if str(payload_dict.get("mode") or "agent").strip().lower() == "normal" else "agent"

        if not client_question:
            return JSONResponse({"error": "Query message cannot be blank"}, status_code=400)

        raw_own_flag = payload_dict.get("use_own_api")
        client_use_own_api = _parse_bool_flag(raw_own_flag) if raw_own_flag is not None else None
        try:
            key_ctx = await asyncio.to_thread(
                UserApiKeyDatabase.resolve_execution_key_context,
                user_id=user_id,
                client_use_own_api=client_use_own_api,
            )
        except PermissionError as auth_err:
            return JSONResponse({"error": str(auth_err), "reply": f"❌ {auth_err}", "auth_required": True}, status_code=401)
        except ValueError as key_err:
            return JSONResponse({"error": str(key_err), "reply": f"❌ {key_err}"}, status_code=400)

        if chat_mode == "normal":
            # Normal Chatbot mode stays strictly isolated from Web Agent findings & attached documents.
            effective_context = ""
        else:
            effective_context = attached_findings
            if not effective_context and user_id:
                try:
                    recent_tasks = TaskHistoryDatabase.list_recent_tasks(user_id=user_id, limit=1)
                    if recent_tasks and isinstance(recent_tasks[0], dict):
                        last_task = str(recent_tasks[0].get("task") or "").strip()
                        if last_task:
                            outcome_word = "Succeeded" if recent_tasks[0].get("succeeded") else "Finished/Failed"
                            effective_context = (
                                f"LAST WEB AGENT TASK (what the user asked Web Agent to do):\n{last_task}\n"
                                f"Status: {outcome_word}"
                            )
                except Exception:
                    pass
            if doc_slot_key:
                active_doc = doc_store.get_active_document(slot_key=doc_slot_key)
                if active_doc:
                    doc_block = format_attached_document_block(active_doc["filename"], active_doc["content"])
                    effective_context = f"{effective_context}\n\n{doc_block}".strip() if effective_context else doc_block

        ConfigRegistry.sync_environment()
        dialogue_kwargs: Dict[str, Any] = {}
        if chat_mode == "normal":
            dialogue_kwargs["chat_mode"] = "normal"
        try:
            if key_ctx["strict_explicit_only"]:
                assistant_statement = await execute_dialogue_query(
                    prompt_query=client_question,
                    past_conversation=prior_messages,
                    context_brief=effective_context,
                    timeout_allowance=12.0,
                    explicit_keys=key_ctx["explicit_keys"],
                    strict_explicit_only=True,
                    **dialogue_kwargs,
                )
            else:
                assistant_statement = await execute_dialogue_query(
                    prompt_query=client_question,
                    past_conversation=prior_messages,
                    context_brief=effective_context,
                    timeout_allowance=12.0,
                    **dialogue_kwargs,
                )
        finally:
            if chat_mode != "normal" and doc_slot_key and doc_store.get_status(slot_key=doc_slot_key).get("has_document"):
                try:
                    doc_store.clear_document(slot_key=doc_slot_key)
                    doc_consumed = True
                except Exception:
                    pass

        saved_to_history = False
        if user_id and chat_mode != "normal":
            try:
                ChatHistoryDatabase.record_turn(
                    user_id=user_id,
                    user_message=client_question,
                    assistant_reply=assistant_statement,
                )
                saved_to_history = True
            except Exception as chat_hist_err:
                service_logger.warning(f"Could not save chat history: {chat_hist_err}")

        return JSONResponse({
            "reply": assistant_statement,
            "mode": chat_mode,
            "saved_to_history": saved_to_history,
            "document_consumed": doc_consumed,
        })

    except ValueError as validation_err:
        return JSONResponse({"error": str(validation_err)}, status_code=400)
    except Exception as caught_fault:
        fault_diagnostic = analyze_provider_exception(caught_fault)
        if fault_diagnostic:
            guidance_advice = (
                f"⚠️ **{fault_diagnostic['provider_title']} Boundary Hit ({fault_diagnostic['category'].replace('_', ' ').title()})**\n\n"
                f"The AI provider exceeded quota or connection limits.\n\n"
                f"**Recommendations:**\n"
                f"1. Wait 30-60 seconds for renewal.\n"
                f"2. Add alternative provider keys in the configuration bar."
            )
            http_status = 429 if "rate" in fault_diagnostic["category"] else 403
            return JSONResponse({
                "is_api_limit": True,
                "api_name": fault_diagnostic["provider_title"],
                "limit_type": fault_diagnostic["category"],
                "error": str(caught_fault),
                "reply": guidance_advice,
                "document_consumed": doc_consumed,
            }, status_code=http_status)

        return JSONResponse({
            "error": str(caught_fault),
            "reply": f"❌ Error: {str(caught_fault)}",
            "document_consumed": doc_consumed,
        }, status_code=500)


async def _extract_optional_run_token(incoming_call) -> str:
    try:
        body = await incoming_call.json()
        if isinstance(body, dict):
            return str(body.get("run_token") or "").strip()
    except Exception:
        pass
    return str(incoming_call.query_params.get("run_token") or "").strip()


async def resume_verification_action(incoming_call):
    try:
        run_token = await _extract_optional_run_token(incoming_call)
        coordinator = HumanVerificationCoordinator.get_coordinator()
        resumed = coordinator.resolve_verification()
        if not resumed and run_token and is_serverless_environment() and SupabaseStore.is_available():
            try:
                await asyncio.to_thread(SupabaseStore.publish_control_signal, run_token, "resume_verification")
                resumed = True
            except Exception as signal_err:
                service_logger.warning("Could not publish resume_verification control signal: %s", signal_err)
        if resumed:
            return JSONResponse({
                "success": True,
                "message": "Human verification confirmed. Resuming browser agent...",
            })
        return JSONResponse({
            "success": False,
            "message": "No active verification gate found to resume.",
        }, status_code=200)
    except Exception as caught_fault:
        return JSONResponse({"error": str(caught_fault)}, status_code=500)


async def continue_missing_info_action(incoming_call):
    try:
        run_token = await _extract_optional_run_token(incoming_call)
        coordinator = MissingInfoCoordinator.get_coordinator()
        resumed = coordinator.resolve_continue()
        if not resumed and run_token and is_serverless_environment() and SupabaseStore.is_available():
            try:
                await asyncio.to_thread(SupabaseStore.publish_control_signal, run_token, "continue_missing_info")
                resumed = True
            except Exception as signal_err:
                service_logger.warning("Could not publish continue_missing_info control signal: %s", signal_err)
        if resumed:
            return JSONResponse({
                "success": True,
                "message": "Continue confirmed. Resuming browser agent...",
            })
        return JSONResponse({
            "success": False,
            "message": "No active missing-information pause found.",
        }, status_code=200)
    except Exception as caught_fault:
        return JSONResponse({"error": str(caught_fault)}, status_code=500)


async def get_document_status_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {
                "has_document": False,
                "doc_id": None,
                "filename": None,
                "size_bytes": 0,
                "line_count": 0,
                "field_count": 0,
                "preview": "",
                "use_document": False,
                "auth_required": True,
            },
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )
    slot_key = slot_key_for_user(user["id"]) or "default"
    return JSONResponse(
        {**AttachedDocumentStore.get_store().get_status(slot_key=slot_key), "auth_required": False},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


async def upload_document_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {
                "success": False,
                "auth_required": True,
                "error": "Please sign in or create an account to attach documents.",
            },
            status_code=401,
        )
    try:
        content_type = (incoming_call.headers.get("content-type") or "").lower()
        filename = ""
        raw_payload: bytes | str = ""

        if "multipart/form-data" in content_type:
            form_data = await incoming_call.form()
            uploaded_file = form_data.get("file")
            if uploaded_file is None or not hasattr(uploaded_file, "read"):
                return JSONResponse({"success": False, "error": "No document file provided."}, status_code=400)
            filename = getattr(uploaded_file, "filename", "") or ""
            raw_payload = await uploaded_file.read()
        else:
            payload_dict = await _read_json_dict(incoming_call)
            filename = str(payload_dict.get("filename") or "")
            raw_payload = str(payload_dict.get("content") or "")

        slot_key = slot_key_for_user(user["id"]) or "default"
        status = AttachedDocumentStore.get_store().set_document(filename, raw_payload, slot_key=slot_key)
        return JSONResponse({"success": True, **status})
    except ValueError as validation_err:
        return JSONResponse({"success": False, "error": str(validation_err)}, status_code=400)
    except Exception as caught_fault:
        return JSONResponse({"success": False, "error": str(caught_fault)}, status_code=500)


async def delete_document_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {
                "success": False,
                "auth_required": True,
                "error": "Please sign in or create an account to manage attached documents.",
            },
            status_code=401,
        )
    try:
        slot_key = slot_key_for_user(user["id"]) or "default"
        status = AttachedDocumentStore.get_store().clear_document(slot_key=slot_key)
        return JSONResponse({"success": True, **status})
    except Exception as caught_fault:
        return JSONResponse({"success": False, "error": str(caught_fault)}, status_code=500)


async def toggle_document_mode_action(incoming_call):
    user = resolve_user_from_request(incoming_call)
    if not user:
        return JSONResponse(
            {
                "success": False,
                "auth_required": True,
                "error": "Please sign in or create an account to toggle attached document mode.",
            },
            status_code=401,
        )
    try:
        payload_dict = await _read_json_dict(incoming_call)
        enabled = _parse_bool_flag(payload_dict.get("enabled"), default=False)
        slot_key = slot_key_for_user(user["id"]) or "default"
        status = AttachedDocumentStore.get_store().set_use_document(enabled, slot_key=slot_key)
        return JSONResponse({"success": True, **status})
    except ValueError as validation_err:
        return JSONResponse({"success": False, "error": str(validation_err)}, status_code=400)
    except Exception as caught_fault:
        return JSONResponse({"success": False, "error": str(caught_fault)}, status_code=500)


async def stop_browser_task_action(incoming_call):
    try:
        run_token = await _extract_optional_run_token(incoming_call)
        task_coordinator = TaskExecutionCoordinator.get_coordinator()
        stopped = await task_coordinator.request_stop(terminate_browser=True)
        if not stopped and run_token and is_serverless_environment() and SupabaseStore.is_available():
            try:
                await asyncio.to_thread(SupabaseStore.publish_control_signal, run_token, "stop")
                stopped = True
            except Exception as signal_err:
                service_logger.warning("Could not publish stop control signal: %s", signal_err)
        if stopped:
            return JSONResponse({
                "success": True,
                "message": "Task and browser agent stopped.",
            })
        return JSONResponse({
            "success": False,
            "message": "No active task running to stop.",
        }, status_code=200)
    except Exception as caught_fault:
        return JSONResponse({"success": False, "error": str(caught_fault)}, status_code=500)


def _read_worker_log_tail(workspace_path: Optional[Path], max_chars: int = 1200) -> str:
    if workspace_path is None:
        return ""
    worker_log = workspace_path / ".browser-use" / "worker.log"
    if not worker_log.is_file():
        return ""
    try:
        text = worker_log.read_text(encoding="utf-8", errors="replace").strip()
        return text[-max_chars:] if len(text) > max_chars else text
    except OSError:
        return ""


async def browser_agent_stream(incoming_call):
    goal_directive = incoming_call.query_params.get("task", "").strip()
    run_token = (incoming_call.query_params.get("run_token") or "").strip() or None
    is_background = (
        incoming_call.query_params.get("background_mode")
        or incoming_call.query_params.get("headless", "false")
    ).lower() == "true"
    use_open_flag = incoming_call.query_params.get("use_open_browser", "false").lower() == "true"
    raw_browser_param = (
        incoming_call.query_params.get("browser")
        or incoming_call.headers.get("x-client-browser")
        or ""
    ).strip() or None

    try:
        requested_browser_id = resolve_browser_id(raw_browser_param)
        browser_mode = "attached" if use_open_flag else normalize_browser_mode(incoming_call.query_params.get("browser_mode"))
        if requested_browser_id is None and browser_mode == "attached":
            raw_mode_val = (incoming_call.query_params.get("browser_mode") or "").strip().lower()
            if raw_mode_val in {"chrome", "edge", "brave"}:
                requested_browser_id = raw_mode_val
    except ValueError as mode_err:
        mode_err_msg = str(mode_err)

        async def _invalid_mode_stream():
            yield f"data: {json.dumps({'type': 'error', 'text': mode_err_msg})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return StreamingResponse(_invalid_mode_stream(), media_type="text/event-stream")

    if is_serverless_environment() and browser_mode == "attached":
        browser_label = get_browser_spec(requested_browser_id)["label"]
        serverless_msg = (
            f"This app is running on Vercel cloud, which cannot directly attach to {browser_label} on your computer. "
            "Use Cloud Browser mode (recommended) so it runs in the cloud and opens a live tab in front of you."
        )

        async def _serverless_attached_stream():
            yield f"data: {json.dumps({'type': 'error', 'text': serverless_msg})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return StreamingResponse(_serverless_attached_stream(), media_type="text/event-stream")

    if is_serverless_environment() and browser_mode == "isolated" and ConfigRegistry.lookup_secret("BROWSER_USE_API_KEY"):
        browser_mode = "cloud"

    if not is_serverless_environment() and browser_mode == "isolated" and task_requires_logged_in_session(goal_directive):
        browser_mode = "attached"

    if browser_mode == "cloud" and task_requires_logged_in_session(goal_directive):
        browser_label = get_browser_spec(requested_browser_id)["label"]
        cloud_session_msg = (
            f"This task asks to use an account already logged in inside {browser_label}, "
            "which Cloud Browser cannot access (Cloud Browser runs in an isolated remote guest session with no saved logins). "
            "Open Permissions above → Download Extension (.zip) once, load it in your browser, and refresh so tasks run in a real tab beside Web Agent with your logins."
        )

        async def _cloud_session_guard_stream():
            yield f"data: {json.dumps({'type': 'error', 'text': cloud_session_msg})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return StreamingResponse(_cloud_session_guard_stream(), media_type="text/event-stream")

    effective_background = False if browser_mode == "attached" else is_background
    user = resolve_user_from_request(incoming_call)
    user_id = user["id"] if user else None
    doc_slot_key = slot_key_for_user(user_id)

    raw_own_param = incoming_call.query_params.get("use_own_api")
    client_use_own_api = _parse_bool_flag(raw_own_param) if raw_own_param is not None else None
    try:
        key_ctx = UserApiKeyDatabase.resolve_execution_key_context(
            user_id=user_id,
            client_use_own_api=client_use_own_api,
        )
    except (PermissionError, ValueError) as key_err:
        key_err_msg = str(key_err)

        async def _own_api_guard_stream():
            yield f"data: {json.dumps({'type': 'error', 'text': key_err_msg})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return StreamingResponse(_own_api_guard_stream(), media_type="text/event-stream")

    use_doc_param = incoming_call.query_params.get("use_document")
    doc_id_param = (incoming_call.query_params.get("doc_id") or "").strip() or None
    doc_store = AttachedDocumentStore.get_store()
    run_use_document = (use_doc_param or "false").lower() == "true"

    if run_use_document and not doc_slot_key:
        async def _auth_doc_stream():
            yield f"data: {json.dumps({'type': 'error', 'text': 'Please sign in or create an account to attach and use documents.'})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return StreamingResponse(_auth_doc_stream(), media_type="text/event-stream")

    if use_doc_param is not None and doc_slot_key:
        doc_store.set_use_document(run_use_document, slot_key=doc_slot_key)

    if not goal_directive:
        async def _missing_goal_stream():
            yield f"data: {json.dumps({'type': 'error', 'text': 'Task directive is required'})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return StreamingResponse(_missing_goal_stream(), media_type="text/event-stream")

    active_doc = (
        doc_store.get_active_document(expected_doc_id=doc_id_param, slot_key=doc_slot_key)
        if (run_use_document and doc_slot_key)
        else None
    )
    if run_use_document and active_doc is None:
        async def _missing_doc_stream():
            yield f"data: {json.dumps({'type': 'error', 'text': 'Attached document mode is ON, but no .txt or .md document is currently uploaded. Please upload a document or turn the toggle OFF.'})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        return StreamingResponse(_missing_doc_stream(), media_type="text/event-stream")

    stream_queue = asyncio.Queue()
    event_loop_ref = asyncio.get_running_loop()
    collector_broker = ConsoleLogCollector(stream_queue, event_loop_ref)
    collector_broker.setFormatter(logging.Formatter("%(message)s"))

    agent_logger_handle = logging.getLogger("browser_use")
    agent_logger_handle.addHandler(collector_broker)

    coordinator = HumanVerificationCoordinator.get_coordinator()
    coordinator.reset()
    if hasattr(coordinator, "set_run_token"):
        coordinator.set_run_token(run_token)
    missing_info_coordinator = MissingInfoCoordinator.get_coordinator()
    missing_info_coordinator.reset()
    if hasattr(missing_info_coordinator, "set_run_token"):
        missing_info_coordinator.set_run_token(run_token)

    task_coordinator = TaskExecutionCoordinator.get_coordinator()
    run_id, stop_event = task_coordinator.begin_run()
    manager_handle = BrowserSessionManager.obtain_manager()
    workspace_holder: dict[str, Optional[Path]] = {"path": None}

    def _on_verification_signal(evt_dict: dict):
        try:
            event_loop_ref.call_soon_threadsafe(
                stream_queue.put_nowait,
                {"__custom_event__": True, **evt_dict}
            )
        except Exception:
            pass

    coordinator.register_listener(_on_verification_signal)
    missing_info_coordinator.register_listener(_on_verification_signal)

    def _on_doc_toggle_changed(new_enabled: bool):
        msg = (
            "📄 Attached document mode turned ON — upcoming form fields will use the attached document."
            if new_enabled
            else "📄 Attached document mode turned OFF — continuing normally without reading the attached document."
        )
        try:
            event_loop_ref.call_soon_threadsafe(stream_queue.put_nowait, msg)
        except Exception:
            pass

    doc_store.register_toggle_listener(_on_doc_toggle_changed)

    initial_doc_id = active_doc["doc_id"] if active_doc else None
    hook_state = {"ever_toggled": False}

    def _live_doc_context_hook() -> Optional[str]:
        if not doc_slot_key:
            return None
        current_enabled = doc_store.is_enabled(slot_key=doc_slot_key)
        snapshot = doc_store.get_document_snapshot(slot_key=doc_slot_key) if current_enabled else None
        current_doc_id = snapshot["doc_id"] if snapshot else None
        if current_enabled != run_use_document:
            hook_state["ever_toggled"] = True
        elif current_enabled and current_doc_id != initial_doc_id:
            hook_state["ever_toggled"] = True
        if current_enabled == run_use_document and not hook_state["ever_toggled"]:
            return None
        if not current_enabled:
            return (
                "[LIVE SETTING UPDATE: User turned OFF 'Use attached document to fill details'. "
                "Stop using any attached document and do NOT pause for missing document info; "
                "fill remaining fields normally based on the task message.]"
            )
        if not snapshot:
            return None
        return (
            "[LIVE SETTING UPDATE: User turned ON 'Use attached document to fill details'. "
            "Use the attached document below (or explicit task instructions) to answer website form questions. "
            "Do NOT guess or invent missing values; if a question is NOT answered in this document, "
            "fill known fields first and immediately call `pause_for_human_verification` with reason starting "
            "with `MISSING_DOC_INFO: ` followed by the missing field names.]\n"
            + format_attached_document_block(snapshot["filename"], snapshot["content"])
        )

    def _format_stream_packet(packet: Any) -> str:
        if isinstance(packet, dict) and packet.get("__custom_event__"):
            payload = {k: v for k, v in packet.items() if k != "__custom_event__"}
            payload.setdefault("type", "verification_required")
            return f"data: {json.dumps(payload)}\n\n"
        return f"data: {json.dumps({'type': 'log', 'text': str(packet)})}\n\n"

    async def _is_client_disconnected() -> bool:
        try:
            return await incoming_call.is_disconnected()
        except Exception:
            return False

    async def _stream_producer():
        async_worker = None
        active_browser_spec = get_browser_spec(requested_browser_id)
        active_browser_label = active_browser_spec["label"]
        try:
            start_status = (
                f"Attaching to your open {active_browser_label} browser session..."
                if browser_mode == "attached"
                else (
                    "Starting Cloud Browser Navigation Pipeline..."
                    if browser_mode == "cloud"
                    else f"Starting {active_browser_label} Browser Navigation Pipeline..."
                )
            )
            yield f"data: {json.dumps({'type': 'status', 'text': start_status})}\n\n"

            def _publish_status(status_memo: str):
                try:
                    event_loop_ref.call_soon_threadsafe(stream_queue.put_nowait, status_memo)
                except Exception:
                    pass

            def _publish_model_event(evt_dict: dict):
                try:
                    event_loop_ref.call_soon_threadsafe(
                        stream_queue.put_nowait,
                        {"__custom_event__": True, **evt_dict},
                    )
                except Exception:
                    pass

            async def _execute_pipeline():
                llm_kwargs: dict[str, Any] = {
                    "on_model_event": _publish_model_event,
                    "stop_event": stop_event,
                    "task_goal": goal_directive,
                    "persist_history": True,
                    "dynamic_context_hook": _live_doc_context_hook,
                }
                if key_ctx["strict_explicit_only"]:
                    llm_kwargs["explicit_keys"] = key_ctx["explicit_keys"]
                    llm_kwargs["strict_explicit_only"] = True

                llm_task = asyncio.create_task(
                    asyncio.to_thread(
                        construct_agent_llm,
                        _publish_status,
                        **llm_kwargs,
                    )
                )
                try:
                    if isinstance(manager_handle, BrowserSessionManager):
                        manager_handle.preferred_browser = requested_browser_id

                    if browser_mode == "attached":
                        if requested_browser_id in (None, "edge"):
                            await ensure_edge_debugging_ready(
                                on_status=_publish_status,
                                stop_event=stop_event,
                            )
                        else:
                            await ensure_browser_debugging_ready(
                                browser_id=requested_browser_id,
                                on_status=_publish_status,
                                stop_event=stop_event,
                            )
                        browser_handle = await manager_handle.acquire_session(
                            background_operation=False,
                            browser_mode="attached",
                        )
                        if getattr(browser_handle, "kind", None) == "cdp" and not getattr(browser_handle, "_env", None):
                            _publish_status(
                                f"Connecting to {active_browser_label} — click 'Allow' if {active_browser_label} shows an 'Allow remote debugging?' prompt..."
                            )
                        ui_netloc = getattr(getattr(incoming_call, "url", None), "netloc", None)
                        tab_params = inspect.signature(ensure_attached_working_tab).parameters
                        if "always_new_tab" in tab_params:
                            await ensure_attached_working_tab(
                                browser_handle,
                                ui_netloc=ui_netloc,
                                always_new_tab=True,
                            )
                        else:
                            await ensure_attached_working_tab(browser_handle, ui_netloc=ui_netloc)
                        if getattr(browser_handle, "kind", None) == "cdp" and callable(getattr(browser_handle, "_daemon_name", None)):
                            daemon_id = browser_handle._daemon_name()
                            if isinstance(daemon_id, str) and daemon_id:
                                try:
                                    from browser_use.browser.browser import _daemon_cdp
                                    await asyncio.to_thread(_daemon_cdp, daemon_id, "Page.bringToFront")
                                except Exception:
                                    pass
                    elif browser_mode == "cloud":
                        configure_serverless_runtime_dirs()
                        browser_handle = await manager_handle.acquire_session(
                            background_operation=False,
                            browser_mode="cloud",
                        )
                        if (
                            getattr(browser_handle, "_env", None) is None
                            and asyncio.iscoroutinefunction(getattr(browser_handle, "start", None))
                        ):
                            await browser_handle.start()
                        live_url = getattr(browser_handle, "live_url", None)
                        if live_url:
                            _publish_model_event({
                                "type": "live_view",
                                "url": live_url,
                                "text": "🌐 Live cloud browser ready — opening in a new tab...",
                            })
                    else:
                        browser_handle = await manager_handle.acquire_session(background_operation=effective_background)
                        if (
                            getattr(browser_handle, "_env", None) is None
                            and asyncio.iscoroutinefunction(getattr(browser_handle, "start", None))
                        ):
                            await browser_handle.start()
                    llm_runtime = await llm_task
                except BaseException:
                    if not llm_task.done():
                        llm_task.cancel()
                    try:
                        await llm_task
                    except BaseException:
                        pass
                    raise
                if llm_runtime is None and (key_ctx["strict_explicit_only"] or not ConfigRegistry.lookup_secret("BROWSER_USE_API_KEY")):
                    raise ValueError(
                        "No AI provider API keys configured (Gemini, Groq, or OpenRouter). "
                        "Open API settings in the top bar to save a key."
                    )
                if isinstance(llm_runtime, ResilientModelBridge):
                    active_info = llm_runtime.get_active_info()
                    llm_runtime._initial_event_emitted = True
                    _publish_model_event({
                        "type": "model_status",
                        "status": "active",
                        "provider": active_info["provider"],
                        "provider_label": active_info["provider_label"],
                        "model": active_info["model"],
                        "switch_count": active_info["switch_count"],
                        "step": 1,
                        "text": f"🤖 [Model Active] {active_info['provider_label']} ({active_info['model']}) — starting execution",
                    })
                if run_use_document and active_doc is not None:
                    _publish_status(
                        f"📄 Attached document active: {active_doc['filename']} "
                        f"({active_doc['field_count']} fields, {active_doc['line_count']} lines)"
                    )
                    verification_controller = build_verification_controller(
                        include_document_tools=True,
                        expected_doc_id=doc_id_param,
                        slot_key=doc_slot_key or "default",
                    )
                    system_extension = build_document_guided_directives(
                        BROWSER_SPEED_DIRECTIVES,
                        active_doc["filename"],
                        active_doc["content"],
                    )
                else:
                    verification_controller = build_verification_controller(
                        slot_key=doc_slot_key or "default",
                    )
                    system_extension = BROWSER_SPEED_DIRECTIVES

                default_reasoning = "low" if is_serverless_environment() else "medium"
                reasoning_level = (ConfigRegistry.lookup_secret("AGENT_REASONING") or default_reasoning).lower()
                if reasoning_level not in {"low", "medium", "high"}:
                    reasoning_level = default_reasoning

                workspace_path = prepare_agent_workspace()
                workspace_holder["path"] = workspace_path

                max_context_chars = max(
                    20_000,
                    int(ConfigRegistry.read_numeric_setting("AGENT_MAX_CONTEXT_CHARS", 75_000)),
                )

                navigation_agent = Agent(
                    task=goal_directive,
                    llm=llm_runtime,
                    browser=browser_handle,
                    controller=verification_controller,
                    extend_system_message=system_extension,
                    reasoning=reasoning_level,
                    workspace=workspace_path,
                    max_context_chars=max_context_chars,
                    highlight_actions=False,
                    mode="ultrafast",
                    judge=False,
                )
                if isinstance(llm_runtime, ResilientModelBridge) or getattr(llm_runtime, "secondary_engine", None) is not None:
                    navigation_agent._preflighted = True

                run_kwargs: dict[str, Any] = {}
                try:
                    run_params = inspect.signature(navigation_agent.run).parameters
                    if "max_steps" in run_params:
                        run_kwargs["max_steps"] = max(1, int(ConfigRegistry.read_numeric_setting("AGENT_MAX_STEPS", 300)))
                    if "timeout" in run_params:
                        default_timeout = 80.0 if is_serverless_environment() else 3600.0
                        run_kwargs["timeout"] = max(30.0, float(ConfigRegistry.read_numeric_setting("AGENT_MAX_TIMEOUT", default_timeout)))
                except Exception:
                    pass
                return await navigation_agent.run(**run_kwargs)

            async_worker = asyncio.create_task(_execute_pipeline())
            if hasattr(task_coordinator, "attach_task"):
                task_coordinator.attach_task(run_id, async_worker)

            last_remote_stop_poll = 0.0
            last_sse_emit = time.monotonic()
            check_remote_stop = bool(run_token and is_serverless_environment() and SupabaseStore.is_available())

            while not async_worker.done():
                if check_remote_stop and (time.monotonic() - last_remote_stop_poll) >= 1.5:
                    last_remote_stop_poll = time.monotonic()
                    if not SupabaseStore.is_available():
                        check_remote_stop = False
                    else:
                        try:
                            if await asyncio.to_thread(SupabaseStore.check_control_signal, run_token, "stop"):
                                stop_event.set()
                                task_coordinator.stop_requested = True
                        except Exception:
                            pass
                if stop_event.is_set() or await _is_client_disconnected():
                    if not async_worker.done():
                        async_worker.cancel()
                    break
                try:
                    packet = await asyncio.wait_for(stream_queue.get(), timeout=0.15)
                    last_sse_emit = time.monotonic()
                    yield _format_stream_packet(packet)
                except asyncio.TimeoutError:
                    now_ts = time.monotonic()
                    if (now_ts - last_sse_emit) >= 10.0:
                        last_sse_emit = now_ts
                        yield ": keepalive\n\n"
                    continue

            if stop_event.is_set() or task_coordinator.stop_requested or await _is_client_disconnected():
                if not async_worker.done():
                    async_worker.cancel()
                    try:
                        await asyncio.wait([async_worker], timeout=2.0)
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(manager_handle.terminate_session(), timeout=5.0)
                except Exception:
                    pass
                if user_id:
                    try:
                        TaskHistoryDatabase.record_task(goal_directive, False, user_id=user_id)
                    except Exception as history_fault:
                        service_logger.warning(f"Could not record stopped task history: {history_fault}")
                yield f"data: {json.dumps({'type': 'stopped', 'text': 'Task and browser agent stopped by user.'})}\n\n"
                return

            while not stream_queue.empty():
                yield _format_stream_packet(stream_queue.get_nowait())

            loop_outcome = await async_worker
            extracted_text, is_healthy = manager_handle.extract_task_conclusion(loop_outcome)
            if not is_healthy and "worker.log" in extracted_text:
                worker_tail = _read_worker_log_tail(workspace_holder.get("path"))
                if worker_tail:
                    extracted_text = f"{extracted_text}\n\nWorker log:\n```\n{worker_tail}\n```"

            if user_id:
                try:
                    TaskHistoryDatabase.record_task(goal_directive, is_healthy, user_id=user_id)
                except Exception as history_fault:
                    service_logger.warning(f"Could not record history: {history_fault}")

            raw_error_detail = getattr(loop_outcome, "error", None) or extracted_text
            yield f"data: {json.dumps({'type': 'result', 'text': extracted_text, 'success': is_healthy, 'is_api_limit': not is_healthy and bool(analyze_provider_exception(raw_error_detail))})}\n\n"

        except asyncio.CancelledError:
            if async_worker is not None and not async_worker.done():
                async_worker.cancel()
            try:
                await asyncio.wait_for(manager_handle.terminate_session(), timeout=5.0)
            except Exception:
                pass
            if user_id:
                try:
                    TaskHistoryDatabase.record_task(goal_directive, False, user_id=user_id)
                except Exception:
                    pass
            yield f"data: {json.dumps({'type': 'stopped', 'text': 'Task and browser agent stopped by user.'})}\n\n"

        except Exception as caught_fault:
            if stop_event.is_set() or task_coordinator.stop_requested:
                try:
                    await asyncio.wait_for(manager_handle.terminate_session(), timeout=5.0)
                except Exception:
                    pass
                if user_id:
                    try:
                        TaskHistoryDatabase.record_task(goal_directive, False, user_id=user_id)
                    except Exception:
                        pass
                yield f"data: {json.dumps({'type': 'stopped', 'text': 'Task and browser agent stopped by user.'})}\n\n"
            else:
                if user_id:
                    try:
                        TaskHistoryDatabase.record_task(goal_directive, False, user_id=user_id)
                    except Exception:
                        pass
                guidance = (
                    format_browser_connection_guidance(caught_fault, target_browser=requested_browser_id)
                    if browser_mode == "attached"
                    else None
                )
                if guidance:
                    yield f"data: {json.dumps({'type': 'error', 'text': guidance})}\n\n"
                else:
                    fault_diagnostic = analyze_provider_exception(caught_fault)
                    if fault_diagnostic:
                        yield f"data: {json.dumps({'type': 'api_limit', 'is_api_limit': True, 'api_name': fault_diagnostic['provider_title'], 'limit_type': fault_diagnostic['category'], 'text': str(caught_fault)})}\n\n"
                    else:
                        err_text = str(caught_fault)
                        if "worker.log" in err_text:
                            worker_tail = _read_worker_log_tail(workspace_holder.get("path"))
                            if worker_tail:
                                err_text = f"{err_text}\n\nWorker log:\n{worker_tail}"
                        yield f"data: {json.dumps({'type': 'error', 'text': err_text})}\n\n"
        finally:
            if is_serverless_environment() and browser_mode == "cloud":
                try:
                    await asyncio.wait_for(manager_handle.terminate_session(), timeout=5.0)
                except Exception:
                    pass
                yield f"data: {json.dumps({'type': 'live_view_ended', 'text': '🌐 Cloud browser session closed.'})}\n\n"
            if run_token and is_serverless_environment() and SupabaseStore.is_available():
                try:
                    await asyncio.to_thread(SupabaseStore.clear_control_signals, run_token)
                except Exception:
                    pass
            if is_serverless_environment():
                ws_path = workspace_holder.get("path")
                if ws_path is not None and ws_path.name.startswith("web-agent-ws-"):
                    shutil.rmtree(ws_path, ignore_errors=True)
            if getattr(task_coordinator, "run_id", run_id) == run_id:
                coordinator.register_listener(None)
                coordinator.reset()
                missing_info_coordinator.register_listener(None)
                missing_info_coordinator.reset()
                doc_store.register_toggle_listener(None)
            if doc_slot_key and doc_store.get_status(slot_key=doc_slot_key).get("has_document"):
                try:
                    doc_store.clear_document(slot_key=doc_slot_key)
                    yield f"data: {json.dumps({'type': 'document_consumed', 'cleared': True})}\n\n"
                except Exception:
                    pass
            task_coordinator.finish_run(run_id)
            agent_logger_handle.removeHandler(collector_broker)
            yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return StreamingResponse(
        _stream_producer(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


async def browser_status_action(incoming_call):
    target_browser = (
        incoming_call.query_params.get("browser")
        or incoming_call.headers.get("x-client-browser")
        or ""
    ).strip() or None
    payload = (
        detect_open_browser_debugging(target_browser=target_browser)
        if target_browser is not None
        else detect_open_browser_debugging()
    )
    return JSONResponse(
        payload,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


async def open_edge_inspect_action(incoming_call):
    try:
        if is_serverless_environment():
            return JSONResponse({
                "success": False,
                "is_serverless": True,
                "message": "Copy edge://inspect/#remote-debugging and open it in a new tab in your Microsoft Edge browser.",
            })
        opened = await asyncio.to_thread(open_edge_inspect_page, True)
        return JSONResponse({
            "success": bool(opened),
            "message": (
                "Opened edge://inspect/#remote-debugging in your Microsoft Edge. "
                "Tick 'Allow remote debugging for this browser instance' there."
            ),
        })
    except Exception as caught_fault:
        return JSONResponse({"success": False, "error": str(caught_fault)}, status_code=500)


async def open_browser_inspect_action(incoming_call):
    try:
        payload_dict = {}
        try:
            payload_dict = await _read_json_dict(incoming_call)
        except Exception:
            payload_dict = {}
        raw_browser = (
            payload_dict.get("browser")
            or incoming_call.query_params.get("browser")
            or incoming_call.headers.get("x-client-browser")
            or "edge"
        )
        try:
            resolved = resolve_browser_id(str(raw_browser)) or "edge"
        except ValueError as unsupported_err:
            return JSONResponse({"success": False, "error": str(unsupported_err)}, status_code=400)

        spec = get_browser_spec(resolved)
        if is_serverless_environment():
            return JSONResponse({
                "success": False,
                "is_serverless": True,
                "browser": spec["label"],
                "inspect_url": spec["inspect_url"],
                "message": f"Copy {spec['inspect_url']} and open it in a new tab in your {spec['label']} browser.",
            })

        opened = await asyncio.to_thread(open_browser_inspect_page, resolved, True)
        return JSONResponse({
            "success": bool(opened),
            "browser": spec["label"],
            "browser_id": resolved,
            "inspect_url": spec["inspect_url"],
            "message": (
                f"Opened {spec['inspect_url']} in {spec['label']}. "
                "Tick 'Allow remote debugging for this browser instance' there."
            ),
        })
    except Exception as caught_fault:
        return JSONResponse({"success": False, "error": str(caught_fault)}, status_code=500)


async def extension_step_action(incoming_call):
    try:
        body = await _read_json_dict(incoming_call)
    except ValueError as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=400)

    user = resolve_user_from_request(incoming_call)
    user_id = user["id"] if user else None

    try:
        result = await plan_extension_step(body, user_id=user_id)
        status_code = 200 if result.get("status") == "ok" else 400
        if result.get("own_api_error") and "sign in" in str(result.get("error", "")).lower():
            status_code = 401
        elif status_code == 400 and "provider key" in str(result.get("error", "")).lower():
            status_code = 503
        return JSONResponse(result, status_code=status_code)
    except Exception as exc:
        return JSONResponse({"status": "error", "error": str(exc)}, status_code=500)


async def download_extension_bundle_action(_incoming_call):
    ext_dir = Path(__file__).resolve().parent.parent / "extension"
    manifest_file = ext_dir / "manifest.json"
    if not manifest_file.is_file():
        return JSONResponse(
            {"status": "error", "error": "Extension directory is not available on this server."},
            status_code=404,
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(ext_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(ext_dir).as_posix()
            if "__pycache__" in rel or rel.endswith(".DS_Store"):
                continue
            zf.write(file_path, arcname=f"web-agent-extension/{rel}")

    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="web-agent-extension.zip"',
            "Cache-Control": "no-store",
        },
    )


async def system_readiness_check(incoming_call):
    ConfigRegistry.sync_environment()
    providers = {
        "openrouter": bool(ConfigRegistry.lookup_secret("OPENROUTER_API_KEY")),
        "gemini": bool(ConfigRegistry.lookup_secret("GOOGLE_API_KEY", "GEMINI_API_KEY")),
        "groq": bool(ConfigRegistry.lookup_secret("GROQ_API_KEY")),
        "openai": bool(ConfigRegistry.lookup_secret("OPENAI_API_KEY")),
        "anthropic": bool(ConfigRegistry.lookup_secret("ANTHROPIC_API_KEY")),
    }
    active_chain = [name for name in ("gemini", "groq", "openrouter") if providers.get(name)]
    ext_ready = (Path(__file__).resolve().parent.parent / "extension" / "manifest.json").is_file()
    return JSONResponse({
        "status": "online",
        "environment": "vercel" if is_serverless_environment() else "local",
        "supabase_configured": SupabaseStore.is_configured(),
        "supabase_available": SupabaseStore.is_available(),
        "cloud_browser_available": bool(ConfigRegistry.lookup_secret("BROWSER_USE_API_KEY")),
        "extension_available": ext_ready,
        "supported_browsers": ["chrome", "edge", "brave"],
        "providers": providers,
        "active_chain": active_chain,
    })


class LocalBridgeCorsMiddleware:
    """Pure-ASGI CORS + Private Network Access middleware without buffering SSE streams."""

    _CORS_HEADERS = [
        (b"access-control-allow-origin", b"*"),
        (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
        (b"access-control-allow-headers", b"Content-Type, Authorization, X-Client-Browser, Cache-Control"),
        (b"access-control-allow-private-network", b"true"),
    ]

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method", "").upper() == "OPTIONS":
            await send({
                "type": "http.response.start",
                "status": 204,
                "headers": [*self._CORS_HEADERS, (b"content-length", b"0")],
            })
            await send({"type": "http.response.body", "body": b""})
            return

        async def _send_with_cors(message):
            if message.get("type") == "http.response.start":
                existing = list(message.get("headers") or [])
                existing_keys = {k.lower() for k, _ in existing}
                for hk, hv in self._CORS_HEADERS:
                    if hk not in existing_keys:
                        existing.append((hk, hv))
                message = {**message, "headers": existing}
            await send(message)

        await self.app(scope, receive, _send_with_cors)


def build_server_app():
    static_assets_path = ConfigRegistry.ui_directory
    configured_routes = [
        Route("/", render_main_interface, methods=["GET"]),
        Route("/live-loading", render_live_loading_page, methods=["GET"]),
        Route("/media/brand_mark.png", serve_brand_mark, methods=["GET"]),
        Route("/logo.png", serve_brand_mark, methods=["GET"]),
        Route("/api/auth/me", auth_me_action, methods=["GET"]),
        Route("/api/auth/signup", auth_signup_action, methods=["POST"]),
        Route("/api/auth/login", auth_login_action, methods=["POST"]),
        Route("/api/auth/logout", auth_logout_action, methods=["POST"]),
        Route("/api/auth/google/start", auth_google_start_action, methods=["GET"]),
        Route("/api/auth/google/callback", auth_google_callback_action, methods=["GET"]),
        Route("/api/chat/history", get_chat_history_action, methods=["GET"]),
        Route("/api/chat/history", delete_chat_history_action, methods=["DELETE"]),
        Route("/api/run", browser_agent_stream, methods=["GET"]),
        Route("/api/stop", stop_browser_task_action, methods=["POST"]),
        Route("/api/resume-verification", resume_verification_action, methods=["POST"]),
        Route("/api/continue-missing-info", continue_missing_info_action, methods=["POST"]),
        Route("/api/document", get_document_status_action, methods=["GET"]),
        Route("/api/document", upload_document_action, methods=["POST"]),
        Route("/api/document", delete_document_action, methods=["DELETE"]),
        Route("/api/document/toggle", toggle_document_mode_action, methods=["POST"]),
        Route("/api/chat", dialogue_turn_action, methods=["POST"]),
        Route("/api/keys", get_keys_action, methods=["GET"]),
        Route("/api/user-keys", get_user_keys_action, methods=["GET"]),
        Route("/api/user-keys", add_user_key_action, methods=["POST"]),
        Route("/api/user-keys", delete_user_key_action, methods=["DELETE"]),
        Route("/api/user-keys/{key_id:int}", delete_user_key_action, methods=["DELETE"]),
        Route("/api/user-keys/toggle", toggle_user_keys_mode_action, methods=["POST"]),
        Route("/api/user-keys/test", test_saved_user_key_action, methods=["POST"]),
        Route("/api/history", get_task_history_action, methods=["GET"]),
        Route("/api/history", record_task_history_action, methods=["POST"]),
        Route("/api/test-key", test_key_action, methods=["POST"]),
        Route("/api/save-key", save_token_action, methods=["POST"]),
        Route("/api/set-key", save_token_action, methods=["POST"]),
        Route("/api/health", system_readiness_check, methods=["GET"]),
        Route("/api/extension/step", extension_step_action, methods=["POST"]),
        Route("/api/extension-bundle.zip", download_extension_bundle_action, methods=["GET"]),
        Route("/api/browser-status", browser_status_action, methods=["GET"]),
        Route("/api/open-edge-inspect", open_edge_inspect_action, methods=["POST"]),
        Route("/api/open-browser-inspect", open_browser_inspect_action, methods=["POST"]),
        Mount("/static", StaticFiles(directory=str(static_assets_path)), name="static"),
    ]
    return LocalBridgeCorsMiddleware(Starlette(routes=configured_routes))


def start_web_server(
    network_host: Optional[str] = None,
    port_number: Optional[int] = None,
    trigger_browser: Optional[bool] = None,
):
    ConfigRegistry.sync_environment()
    resolved_host = network_host or ConfigRegistry.lookup_secret("BROWSER_AGENT_HOST", "HOST") or "127.0.0.1"
    if port_number is None:
        raw_port = int(ConfigRegistry.read_numeric_setting("BROWSER_AGENT_PORT", 0))
        if raw_port <= 0:
            raw_port = int(ConfigRegistry.read_numeric_setting("PORT", 5000))
        resolved_port = max(1, min(65535, raw_port))
    else:
        resolved_port = port_number

    if trigger_browser is None:
        env_open = os.getenv("BROWSER_AGENT_OPEN_BROWSER")
        resolved_trigger = _parse_bool_flag(env_open, default=True) if env_open is not None else True
    else:
        resolved_trigger = trigger_browser

    application_hub = build_server_app()

    if resolved_trigger:
        browser_host = "127.0.0.1" if resolved_host in {"0.0.0.0", "::"} else resolved_host

        def _spawn_browser():
            import time
            time.sleep(1.0)
            webbrowser.open(f"http://{browser_host}:{resolved_port}")
        threading.Thread(target=_spawn_browser, daemon=True).start()

    uvicorn.run(application_hub, host=resolved_host, port=resolved_port, log_level="warning")


if __name__ == "__main__":
    start_web_server()
