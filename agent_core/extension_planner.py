"""
Stateless step planner for the Chrome/Edge/Brave Extension Real-Tab mode.

Reuses the existing Gemini -> Groq -> OpenRouter (plus OpenAI/Anthropic) failover
chain in `agent_core.provider_failover`, supports attached documents, vision
screenshots (with automatic text fallback for text-only providers), and produces
compact action batches for a single browser step (~1-3s per Vercel invocation).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.settings import ModelSettings

from agent_core.document_context import (
    AttachedDocumentStore,
    format_attached_document_block,
    slot_key_for_user,
)
from agent_core.provider_failover import PROVIDER_LABELS, ResilientModelBridge, construct_agent_llm
from core_config.environment_loader import ConfigRegistry, VaultManager
from core_config.history_db import TaskHistoryDatabase, UserApiKeyDatabase


EXTENSION_PLANNER_SYSTEM_PROMPT = """
You are Web Agent executing inside a REAL browser tab next to the Web Agent UI.
On every step you receive the current tab URL, title, DOM inputs, interactive elements,
visible text excerpt, recent step outcomes, and optionally a screenshot.

Respond with ONE raw JSON object (no markdown fences, no commentary outside JSON):
{
  "thought": "Short 1-sentence reason for this step.",
  "actions": [
    { "type": "..." }
  ]
}

ALLOWED ACTIONS:
1. {"type": "navigate", "url": "https://..."}
   Go directly to a full URL in the current tab. Prefer official site homepages or direct authenticated web-app URLs (e.g., https://www.amazon.com, or the web app's main URL rather than a /about marketing page or Google search) — especially when the user asks to use an already logged-in service, even if they casually say "just search" or omit the domain. If EXISTING BROWSER TABS already shows that service open (for example with a specific account path like /u/1/), prefer that exact app origin/path.
2. {"type": "click", "element_id": "el_12", "text_hint": "Search"}
   Click a link, button, tab, checkbox, or menu item from INTERACTIVE ELEMENTS. Always include both element_id and a short text_hint.
3. {"type": "type", "element_id": "in_1", "text_hint": "Search Amazon", "value": "smartphones", "clear": true, "submit": true}
   Type text into an input/textarea from INPUTS. Set "submit": true for search bars and login/filter inputs so you do not waste a second step clicking Search.
4. {"type": "select", "element_id": "in_2", "text_hint": "Sort by", "value": "Price: High to Low"}
   Pick an option from a <select> dropdown (exact label or value).
5. {"type": "press_key", "key": "Enter"}
   Send a keyboard key: Enter, Escape, Tab, ArrowDown, ArrowUp, PageDown, Backspace, Space.
6. {"type": "scroll", "direction": "down", "amount": 700}
   Scroll viewport (direction: down, up, top, bottom).
7. {"type": "wait", "ms": 1200}
   Brief wait (200-4000ms) for dynamic results or SPAs to finish loading.
8. {"type": "new_tab", "url": "https://..."}
   Open a new adjacent managed tab only when parallel comparison or a second site is needed.
9. {"type": "switch_tab", "tab_id": 123}
   Switch focus to another tab_id listed under MANAGED TABS.
10. {"type": "extract"}
    Read a fuller page text excerpt when snippets are truncated before calling finish.
11. {"type": "pause_for_human_verification", "reason": "Describe CAPTCHA, 2FA/OTP, sign-in, or checkout confirmation clearly."}
    CRITICAL RULE: If you see a CAPTCHA, human verification gate, 2FA/OTP prompt, an actual password/credential sign-in form with NO signed-in session available, or final irreversible Checkout/Pay button, STOP acting immediately and emit ONLY this action. Do NOT pause merely because a marketing/about page or search result shows a "Sign in" link — navigate to the web app's direct URL (or click "Open"/"Go to" app) first. If an Account Chooser ("Choose an account") shows already-signed-in accounts, click the active/requested signed-in account instead of pausing.
12. {"type": "pause_for_missing_document_info", "prompt": "List exact missing fields needed from the user."}
    Emit ONLY when Attached Document Mode is enabled and a required form field cannot be answered from the document or user notes.
13. {"type": "finish", "succeeded": true, "result": "Clear Markdown answer based ONLY on verified facts currently observed on the page."}
    Emit ONLY after completing the task or confirming why it cannot proceed further. Include clickable Markdown links [Label](https://...) for inspected pages/products. Never hallucinate numbers, prices, or unavailable specs.

SPEED & BATCHING RULES:
- On blank/internal pages ("about:blank"), immediately navigate to the target site's root URL.
- If a site shows an error page ("Something went wrong", 404, blocked page), navigate back to the root homepage and use the site's native search bar.
- For multi-field forms or filter sequences whose inputs/controls are all visible, batch consecutive "type" / "select" / "click" actions (up to 6-8 actions) in ONE step, ending on submit/search or stopping before final pay/checkout.
- Never batch anything after "navigate", "new_tab", "switch_tab", "pause_*", or "finish".
- Keep "thought" brief (under 12 words) and "result" concise, factual Markdown grounded strictly in observed DOM/page text.
""".strip()


def _extract_balanced_json(text: str) -> Optional[Dict[str, Any]]:
    """Extract the first valid JSON object from an LLM response string."""
    raw = str(text or "").strip()
    if not raw:
        return None

    # Strip optional markdown code fences first.
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        try:
            parsed = json.loads(fenced.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    # Scan for the first balanced {...} object respecting JSON string escaping.
    start = raw.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for idx in range(start, len(raw)):
            ch = raw[idx]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidate = raw[start : idx + 1]
                        try:
                            parsed = json.loads(candidate)
                            if isinstance(parsed, dict):
                                return parsed
                        except json.JSONDecodeError:
                            break
        start = raw.find("{", start + 1)

    return None


def _normalize_actions(raw_actions: Any, parsed: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Sanitize and normalize planned actions into a bounded deterministic list."""
    if not isinstance(raw_actions, list):
        if isinstance(parsed, dict) and parsed.get("result"):
            return [{
                "type": "finish",
                "succeeded": bool(parsed.get("succeeded", True)),
                "result": str(parsed["result"]),
            }]
        return []

    normalized: List[Dict[str, Any]] = []
    terminal_or_nav = {
        "navigate",
        "new_tab",
        "switch_tab",
        "pause_for_human_verification",
        "pause_for_missing_document_info",
        "finish",
    }

    for item in raw_actions:
        if not isinstance(item, dict):
            continue
        action_type = str(item.get("type") or "").strip().lower()
        if not action_type:
            continue

        clean_item: Dict[str, Any] = {"type": action_type}
        if action_type in {"navigate", "new_tab"}:
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            clean_item["url"] = url
        elif action_type == "click":
            clean_item["element_id"] = str(item.get("element_id") or "").strip()
            clean_item["text_hint"] = str(item.get("text_hint") or "").strip()[:100]
        elif action_type == "type":
            clean_item["element_id"] = str(item.get("element_id") or "").strip()
            clean_item["text_hint"] = str(item.get("text_hint") or "").strip()[:100]
            clean_item["value"] = "" if item.get("value") is None else str(item["value"])
            clean_item["clear"] = bool(item.get("clear", True))
            clean_item["submit"] = bool(item.get("submit", False))
        elif action_type == "select":
            clean_item["element_id"] = str(item.get("element_id") or "").strip()
            clean_item["text_hint"] = str(item.get("text_hint") or "").strip()[:100]
            clean_item["value"] = "" if item.get("value") is None else str(item["value"])
        elif action_type == "press_key":
            clean_item["key"] = str(item.get("key") or "Enter").strip()[:24]
        elif action_type == "scroll":
            clean_item["direction"] = str(item.get("direction") or "down").strip().lower()
            try:
                clean_item["amount"] = max(120, min(2500, int(item.get("amount") or 700)))
            except (TypeError, ValueError):
                clean_item["amount"] = 700
        elif action_type == "wait":
            try:
                clean_item["ms"] = max(200, min(4000, int(item.get("ms") or 1000)))
            except (TypeError, ValueError):
                clean_item["ms"] = 1000
        elif action_type == "switch_tab":
            if item.get("tab_id") is None:
                continue
            clean_item["tab_id"] = item["tab_id"]
        elif action_type == "pause_for_human_verification":
            clean_item["reason"] = str(
                item.get("reason") or "Please complete verification or login in the browser tab."
            ).strip()
        elif action_type == "pause_for_missing_document_info":
            clean_item["prompt"] = str(
                item.get("prompt") or item.get("reason") or "Please provide missing document details."
            ).strip()
        elif action_type == "finish":
            clean_item["succeeded"] = bool(item.get("succeeded", True))
            clean_item["result"] = str(
                item.get("result") or item.get("answer") or "Task finished."
            ).strip()
        elif action_type == "extract":
            pass
        else:
            continue

        normalized.append(clean_item)
        if action_type in terminal_or_nav or len(normalized) >= 8:
            break

    return normalized


def _format_observation_prompt(
    *,
    task: str,
    step: int,
    max_steps: int,
    observation: Dict[str, Any],
    history: Sequence[Dict[str, Any]],
    chat_history: Sequence[Dict[str, Any]],
    document_block: Optional[str],
    user_notes: Sequence[str],
    tabs: Sequence[Dict[str, Any]],
    open_tabs: Sequence[Dict[str, Any]] = (),
) -> str:
    """Format compact structured context for one stateless planner step."""
    lines: List[str] = [
        f"TASK: {task.strip()}",
        f"STEP: {step} / {max_steps}",
    ]

    if chat_history:
        prior_lines = []
        for turn in list(chat_history)[-4:]:
            if not isinstance(turn, dict):
                continue
            role = str(turn.get("role") or "user").upper()
            content = str(turn.get("content") or turn.get("text") or "").strip()[:300]
            if content:
                prior_lines.append(f"- {role}: {content}")
        if prior_lines:
            lines.append("\nRECENT CONVERSATION CONTEXT:\n" + "\n".join(prior_lines))

    if document_block:
        lines.append("\n" + document_block)
        lines.append(
            "DOCUMENT MODE GUIDANCE: Use values from the attached document for forms/applications. "
            "If a required field cannot be found, call `pause_for_missing_document_info` instead of inventing values."
        )

    if user_notes:
        notes_text = "\n".join(f"- {str(n).strip()}" for n in user_notes if str(n).strip())
        if notes_text:
            lines.append("\nUSER SUPPLIED NOTES:\n" + notes_text)

    if tabs:
        tab_strs = [
            f"tab_id={t.get('tab_id')}{' (ACTIVE)' if t.get('active') else ''}"
            for t in tabs
            if isinstance(t, dict) and t.get("tab_id") is not None
        ]
        if tab_strs:
            lines.append("\nMANAGED TABS: " + ", ".join(tab_strs))

    if open_tabs:
        ref_lines = []
        for ot in list(open_tabs)[:12]:
            if not isinstance(ot, dict):
                continue
            ot_url = str(ot.get("url") or "").strip()[:140]
            ot_title = str(ot.get("title") or "").strip()[:80]
            if ot_url:
                ref_lines.append(f"- {ot_title or '(untitled)'} [{ot_url}]")
        if ref_lines:
            lines.append(
                "\nEXISTING BROWSER TABS (same browser/profile, URL reference only):\n"
                + "\n".join(ref_lines)
            )

    if history:
        hist_lines: List[str] = []
        for rec in list(history)[-8:]:
            if not isinstance(rec, dict):
                continue
            s_num = rec.get("step", "?")
            s_url = str(rec.get("url") or "")[:90]
            outcomes = "; ".join(str(o) for o in (rec.get("outcomes") or []))[:260]
            line = f"- Step {s_num} [{s_url}]: {outcomes}"
            if rec.get("extracted_text"):
                line += f"\n  Extracted: {str(rec['extracted_text'])[:800]}"
            hist_lines.append(line)
        if hist_lines:
            lines.append("\nRECENT STEP OUTCOMES:\n" + "\n".join(hist_lines))

    url = str(observation.get("url") or "about:blank")
    title = str(observation.get("title") or "")
    scroll = observation.get("scroll") or {}
    lines.append(
        f"\nCURRENT TAB:\nURL: {url}\nTitle: {title}\n"
        f"Viewport: y={scroll.get('sy', 0)}/{scroll.get('ph', 0)} (vh={scroll.get('vh', 0)})"
    )

    dialogs = observation.get("dialogs") or []
    if dialogs:
        lines.append("OPEN DIALOGS: " + json.dumps(dialogs[:3], ensure_ascii=False))

    inputs = observation.get("inputs") or []
    if inputs:
        compact_inputs = []
        for inp in inputs[:30]:
            if not isinstance(inp, dict):
                continue
            entry: Dict[str, Any] = {
                "id": inp.get("id"),
                "tag": inp.get("tag"),
                "type": inp.get("type"),
                "label": inp.get("label"),
                "value": inp.get("value"),
            }
            if inp.get("required"):
                entry["required"] = True
            if inp.get("options"):
                entry["options"] = inp["options"][:12]
            compact_inputs.append(entry)
        lines.append("INPUTS:\n" + json.dumps(compact_inputs, ensure_ascii=False))
    else:
        lines.append("INPUTS: []")

    items = observation.get("items") or []
    if items:
        compact_items = []
        for it in items[:75]:
            if not isinstance(it, dict):
                continue
            entry = {
                "id": it.get("id"),
                "tag": it.get("tag"),
                "text": it.get("text"),
            }
            if it.get("href"):
                entry["href"] = it["href"]
            if it.get("disabled"):
                entry["disabled"] = True
            compact_items.append(entry)
        lines.append("INTERACTIVE ELEMENTS:\n" + json.dumps(compact_items, ensure_ascii=False))
    else:
        lines.append("INTERACTIVE ELEMENTS: []")

    excerpt = str(observation.get("text_excerpt") or "").strip()[:2400]
    if excerpt:
        lines.append(f"VISIBLE TEXT EXCERPT:\n{excerpt}")

    if observation.get("inspector_error"):
        lines.append(f"DOM NOTE: {observation['inspector_error']}")

    return "\n".join(lines)


def _decode_screenshot(screenshot_b64: Optional[str], mime: str) -> Optional[BinaryContent]:
    raw = str(screenshot_b64 or "").strip()
    if not raw:
        return None
    if raw.startswith("data:") and "," in raw:
        header, raw = raw.split(",", 1)
        m = re.search(r"data:([^;]+)", header)
        if m:
            mime = m.group(1)
    try:
        img_bytes = base64.b64decode(raw, validate=False)
    except Exception:
        return None
    if not img_bytes or len(img_bytes) > 1_200_000:
        return None
    clean_mime = mime if mime in {"image/jpeg", "image/png", "image/webp"} else "image/jpeg"
    return BinaryContent(data=img_bytes, media_type=clean_mime)


def _extract_response_text(response: Any) -> str:
    if isinstance(response, ModelResponse):
        parts: List[str] = []
        for part in response.parts:
            if isinstance(part, TextPart) and part.content:
                parts.append(part.content)
        return "\n".join(parts).strip()
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content.strip()
    return str(response or "").strip()


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _build_bridge_with_optional_overrides(
    *,
    api_keys: Optional[Dict[str, str]],
    cooldown_providers: Optional[Dict[str, Any]],
    switch_count: int,
    logs: List[str],
    on_model_event: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Any:
    """
    Synchronously construct ResilientModelBridge applying transient API key
    overrides (without awaiting inside the env override window) and restoring
    previous provider cooldowns carried across stateless Vercel steps.
    """
    ConfigRegistry.sync_environment()

    saved_env: Dict[str, Optional[str]] = {}
    if isinstance(api_keys, dict) and api_keys:
        for provider_key, token_val in api_keys.items():
            clean_token = str(token_val or "").strip()
            mapped = VaultManager.PROVIDER_VAR_MAP.get(str(provider_key or "").strip().lower())
            env_var = mapped[0] if isinstance(mapped, tuple) else mapped
            if env_var and clean_token:
                vars_to_set = [env_var]
                if env_var == "GOOGLE_API_KEY":
                    vars_to_set.append("GEMINI_API_KEY")
                for target_var in vars_to_set:
                    if target_var not in saved_env:
                        saved_env[target_var] = os.environ.get(target_var)
                    os.environ[target_var] = clean_token

    try:
        bridge = construct_agent_llm(
            on_status_change=lambda msg: logs.append(str(msg)),
            on_model_event=on_model_event,
            persist_history=False,
        )
    finally:
        for env_var, prev_val in saved_env.items():
            if prev_val is None:
                os.environ.pop(env_var, None)
            else:
                os.environ[env_var] = prev_val

    if isinstance(bridge, ResilientModelBridge):
        bridge.switch_count = max(0, _safe_int(switch_count, 0))
        if isinstance(cooldown_providers, dict):
            now_mono = time.monotonic()
            for slot in bridge.providers:
                rem = cooldown_providers.get(slot.provider_id)
                if rem is not None:
                    try:
                        rem_s = float(rem)
                        if rem_s > 0.2:
                            slot.cooldown_until = now_mono + rem_s
                    except (TypeError, ValueError):
                        pass

    return bridge


async def _resolve_document_block(
    doc_payload: Any,
    *,
    user_id: Optional[str] = None,
) -> Optional[str]:
    if not user_id:
        return None
    if not isinstance(doc_payload, dict) or not doc_payload.get("enabled"):
        return None

    slot_key = slot_key_for_user(user_id)
    if not slot_key:
        return None

    filename = str(doc_payload.get("name") or doc_payload.get("filename") or "").strip()
    content = str(doc_payload.get("content") or "").strip()
    doc_id = str(doc_payload.get("doc_id") or "").strip() or None

    if not content:
        doc = await asyncio.to_thread(
            AttachedDocumentStore.get_store().get_active_document,
            expected_doc_id=doc_id,
            slot_key=slot_key,
        )
        if not isinstance(doc, dict):
            return None
        filename = str(doc.get("filename") or filename).strip()
        content = str(doc.get("content") or "").strip()

    if not content:
        return None

    return format_attached_document_block(
        filename=filename or "attached_document.txt",
        content=content,
    )


async def plan_extension_step(
    payload: Dict[str, Any],
    *,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Plan the next action batch for a single extension observation step.

    Returns a JSON-serializable dict containing `status`, `thought`, `actions`,
    `model_info`, `provider_state` (`active_provider`, `switch_count`,
    `cooldown_providers`), `document_consumed`, and `logs`.
    """
    task = str(payload.get("task") or "").strip()
    if not task:
        return {"status": "error", "error": "Task prompt cannot be empty."}

    step = max(1, _safe_int(payload.get("step"), 1))
    max_steps = max(1, min(45, _safe_int(payload.get("max_steps"), 20)))
    observation = payload.get("observation") if isinstance(payload.get("observation"), dict) else {}
    history = payload.get("history") if isinstance(payload.get("history"), list) else []
    chat_history = payload.get("chat_history") if isinstance(payload.get("chat_history"), list) else []
    user_notes = payload.get("user_notes") if isinstance(payload.get("user_notes"), list) else []
    tabs = payload.get("tabs") if isinstance(payload.get("tabs"), list) else []
    open_tabs = payload.get("open_tabs") if isinstance(payload.get("open_tabs"), list) else []
    cooldowns_in = payload.get("cooldown_providers") if isinstance(payload.get("cooldown_providers"), dict) else {}
    switch_count_in = max(0, _safe_int(payload.get("switch_count"), 0))
    api_keys = payload.get("api_keys") if isinstance(payload.get("api_keys"), dict) else None
    raw_own_flag = payload.get("use_own_api")
    client_use_own_api = bool(raw_own_flag) if raw_own_flag is not None else None

    try:
        key_ctx = UserApiKeyDatabase.resolve_execution_key_context(
            user_id=user_id,
            client_use_own_api=client_use_own_api,
        )
    except (PermissionError, ValueError) as key_err:
        return {"status": "error", "error": str(key_err), "own_api_error": True}

    logs: List[str] = []
    latest_model_event: Dict[str, Any] = {}

    def _capture_model_event(evt: Dict[str, Any]) -> None:
        if isinstance(evt, dict):
            latest_model_event.clear()
            latest_model_event.update(evt)

    if key_ctx["strict_explicit_only"]:
        bridge = construct_agent_llm(
            on_status_change=lambda msg: logs.append(str(msg)),
            on_model_event=_capture_model_event,
            persist_history=False,
            explicit_keys=key_ctx["explicit_keys"],
            strict_explicit_only=True,
        )
        if isinstance(bridge, ResilientModelBridge):
            bridge.switch_count = max(0, _safe_int(switch_count_in, 0))
            if isinstance(cooldowns_in, dict):
                now_mono = time.monotonic()
                for slot in bridge.providers:
                    rem = cooldowns_in.get(slot.provider_id)
                    if rem is not None:
                        try:
                            rem_s = float(rem)
                            if rem_s > 0.2:
                                slot.cooldown_until = now_mono + rem_s
                        except (TypeError, ValueError):
                            pass
        if bridge is None:
            return {
                "status": "error",
                "error": "No valid personal API keys found. Check your Google Gemini, Groq, and OpenRouter keys.",
            }
    else:
        bridge = _build_bridge_with_optional_overrides(
            api_keys=api_keys,
            cooldown_providers=cooldowns_in,
            switch_count=switch_count_in,
            logs=logs,
            on_model_event=_capture_model_event,
        )

    if bridge is None:
        return {
            "status": "error",
            "error": (
                "No AI provider key is configured. Add Gemini (GOOGLE_API_KEY), Groq (GROQ_API_KEY), "
                "or OpenRouter (OPENROUTER_API_KEY) in Vercel Environment Variables or API Keys."
            ),
        }

    document_block = await _resolve_document_block(payload.get("document"), user_id=user_id)

    user_text = _format_observation_prompt(
        task=task,
        step=step,
        max_steps=max_steps,
        observation=observation,
        history=history,
        chat_history=chat_history,
        document_block=document_block,
        user_notes=user_notes,
        tabs=tabs,
        open_tabs=open_tabs,
    )

    image_part = _decode_screenshot(
        payload.get("screenshot_base64"),
        str(payload.get("screenshot_mime") or "image/jpeg"),
    )
    user_content: Any = [user_text, image_part] if image_part is not None else user_text

    messages = [
        ModelRequest(
            parts=[
                SystemPromptPart(content=EXTENSION_PLANNER_SYSTEM_PROMPT),
                UserPromptPart(content=user_content),
            ]
        )
    ]

    if isinstance(bridge, ResilientModelBridge):
        req_params = ModelRequestParameters(output_mode="text", allow_text_output=True)
        model_response = await bridge.request(
            messages,
            ModelSettings(temperature=0.1, max_tokens=1024, thinking="minimal"),
            req_params,
        )
        raw_text = _extract_response_text(model_response)
        model_info = bridge.get_active_info()
        now_mono = time.monotonic()
        cooldowns_out = {
            slot.provider_id: round(max(0.0, slot.cooldown_until - now_mono), 2)
            for slot in bridge.providers
            if slot.cooldown_until > now_mono + 0.2
        }
        provider_state = {
            "active_provider": model_info.get("provider"),
            "switch_count": model_info.get("switch_count", 0),
            "cooldown_providers": cooldowns_out,
        }
    else:
        # Fallback for direct ChatOpenAI / ChatAnthropic instances or Pydantic AI Models.
        req_params = ModelRequestParameters(output_mode="text", allow_text_output=True)
        provider_id = "custom"
        model_name = str(getattr(bridge, "model_name", None) or getattr(bridge, "model", "ai"))
        if hasattr(bridge, "request"):
            model_response = await bridge.request(
                messages,
                ModelSettings(temperature=0.1, max_tokens=1024),
                req_params,
            )
            raw_text = _extract_response_text(model_response)
            provider_id = str(getattr(bridge, "system", None) or "custom")
        elif hasattr(bridge, "pydantic_model"):
            from browser_use.llm import resolve_model

            resolved_model, extra_settings = resolve_model(bridge)
            merged_settings: Dict[str, Any] = {"max_tokens": 2048}
            if type(bridge).__name__ != "ChatAnthropic":
                merged_settings["temperature"] = 0.1
            if isinstance(extra_settings, dict):
                merged_settings.update(extra_settings)
            model_response = await resolved_model.request(
                messages,
                ModelSettings(**merged_settings),
                req_params,
            )
            raw_text = _extract_response_text(model_response)
            model_name = str(getattr(resolved_model, "model_name", None) or model_name)
            cls_name = type(bridge).__name__
            if cls_name == "ChatOpenAI":
                provider_id = "openai"
            elif cls_name == "ChatAnthropic":
                provider_id = "anthropic"
            elif cls_name == "ChatGoogle":
                provider_id = "gemini"
        elif hasattr(bridge, "ainvoke"):
            lc_messages = [
                {"role": "system", "content": EXTENSION_PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": user_text},
            ]
            raw_resp = await bridge.ainvoke(lc_messages)
            raw_text = _extract_response_text(raw_resp)
        else:
            raise RuntimeError(f"Unsupported model bridge instance: {type(bridge).__name__}")

        model_info = {
            "provider": provider_id,
            "provider_label": PROVIDER_LABELS.get(provider_id, "AI Provider"),
            "model": model_name,
            "switch_count": switch_count_in,
        }
        provider_state = {
            "active_provider": provider_id,
            "switch_count": switch_count_in,
            "cooldown_providers": {},
        }

    parsed = _extract_balanced_json(raw_text)
    if not parsed:
        # If the model gave plain text on step > 1, treat concise answer or re-observe safely.
        thought = "Model response was non-JSON; re-observing current page."
        actions: List[Dict[str, Any]] = [{"type": "wait", "ms": 400}]
        if step >= 2 and raw_text and "http" not in raw_text.lower() and len(raw_text) > 40:
            actions = [{"type": "finish", "succeeded": True, "result": raw_text}]
            thought = "Completed using planner summary."
    else:
        thought = str(parsed.get("thought") or "").strip()
        actions = _normalize_actions(parsed.get("actions"), parsed=parsed)
        if not actions:
            actions = [{"type": "wait", "ms": 500}]

    document_consumed = False
    is_finished = any(act.get("type") == "finish" for act in actions)
    if is_finished:
        slot_key = slot_key_for_user(user_id)
        if slot_key:
            doc_status = await asyncio.to_thread(
                AttachedDocumentStore.get_store().get_status,
                slot_key=slot_key,
            )
            doc_payload = payload.get("document") if isinstance(payload.get("document"), dict) else {}
            if doc_status.get("has_document") or doc_payload.get("enabled") or document_block:
                try:
                    await asyncio.to_thread(
                        AttachedDocumentStore.get_store().clear_document,
                        slot_key=slot_key,
                    )
                    document_consumed = True
                except Exception:
                    pass

        if user_id:
            for act in actions:
                if act.get("type") == "finish":
                    try:
                        await asyncio.to_thread(
                            TaskHistoryDatabase.record_task,
                            task,
                            bool(act.get("succeeded", True)),
                            user_id=user_id,
                        )
                    except Exception:
                        pass
                    break

    return {
        "status": "ok",
        "step": step,
        "thought": thought,
        "actions": actions,
        "model_info": model_info or latest_model_event,
        "provider_state": provider_state,
        "document_consumed": document_consumed,
        "logs": logs,
    }
