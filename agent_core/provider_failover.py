import asyncio
import copy
import logging
import re
import threading
import time
import uuid
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from browser_use import ChatAnthropic, ChatGoogle, ChatOpenAI
from browser_use.agent.loop import WrapperModel
from browser_use.llm import compatible_profile
from pydantic_ai.exceptions import ModelContextWindowExceededError
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters, ModelResponse as BaseModelResponse, ModelSettings

from core_config.environment_loader import ConfigRegistry
from core_config.history_db import TaskHistoryDatabase

failover_logger = logging.getLogger("web_agent.failover")

_GOOGLE_ONLY_SETTINGS = frozenset({"thinking", "max_retries", "google_thinking_config"})
_OPENAI_ONLY_SETTINGS = frozenset({
    "openai_reasoning_effort",
    "openai_reasoning_summary",
    "openai_reasoning_context",
    "openai_store",
    "openai_cache_instructions",
    "openai_include_raw_annotations",
})

DEFAULT_GEMINI_MODEL = "gemini-3-flash-preview"
DEFAULT_GEMINI_FALLBACK_MODELS = (
    "gemini-3-flash-preview",
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-flash-lite-latest",
)
DEFAULT_GROQ_MODEL = "qwen/qwen3.8-27b"
DEFAULT_GROQ_MODELS = (
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
)
DEFAULT_OPENROUTER_MODELS = (
    "nvidia/nemotron-3.5-super-vl:free",
    "google/gemma-4-31b-it:free",
    "openrouter/free",
    "particle-ai/particle-1:free",
    "nvidia/nemotron-3.5-lightning:free",
)
_TEXT_ONLY_MODEL_HINTS = (
    "nemotron-3.5-lightning",
    "nemotron-3-ultra",
    "ernie-5.5-flash",
    "lfm-3",
    "flint-v1",
    "particle-1",
    "gpt-oss",
    "qwen3.8",
)

PROVIDER_LABELS = {
    "gemini": "Google Gemini",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "anthropic": "Anthropic Claude",
}


def _model_label(model: Any, fallback: str = "") -> str:
    return getattr(model, "model_name", None) or getattr(model, "model", None) or fallback or type(model).__name__


def _sanitize_secondary_params(tuning_params: Optional[ModelSettings]) -> Optional[ModelSettings]:
    if not isinstance(tuning_params, dict):
        return tuning_params
    cleaned = {
        k: v
        for k, v in tuning_params.items()
        if k not in _GOOGLE_ONLY_SETTINGS and not str(k).startswith("google_")
    }
    return cleaned  # type: ignore[return-value]


def _sanitize_settings_for_provider(
    provider_id: str,
    tuning_params: Optional[ModelSettings],
    *,
    drop_tool_choice: bool = False,
) -> Optional[ModelSettings]:
    if not isinstance(tuning_params, dict):
        return tuning_params
    if provider_id == "gemini":
        cleaned = {
            k: v
            for k, v in tuning_params.items()
            if k not in _OPENAI_ONLY_SETTINGS and not str(k).startswith("openai_")
        }
    else:
        cleaned = {
            k: v
            for k, v in tuning_params.items()
            if k not in _GOOGLE_ONLY_SETTINGS and not str(k).startswith("google_")
        }
    if drop_tool_choice and "tool_choice" in cleaned:
        cleaned["tool_choice"] = "auto"
    return cleaned  # type: ignore[return-value]


def _is_token_or_context_error(failure: Any) -> bool:
    if isinstance(failure, ModelContextWindowExceededError):
        return True
    text = str(failure).lower() if failure is not None else ""
    return any(
        token in text
        for token in (
            "context_length",
            "context length",
            "context window",
            "maximum context",
            "too many tokens",
            "token limit",
            "tokens per minute",
            "tpm",
            "request too large",
            "payload too large",
            "413",
            "input too long",
            "prompt is too long",
            "exceeds the maximum",
            "token count",
        )
    )


def _is_image_unsupported_error(failure: Any) -> bool:
    text = str(failure).lower() if failure is not None else ""
    if "image" not in text and "vision" not in text and "multimodal" not in text and "image_url" not in text:
        return False
    return any(
        marker in text
        for marker in (
            "not support",
            "unsupported",
            "invalid",
            "cannot",
            "at least 32",
            "minimum",
            "only text",
            "text-only",
            "400",
        )
    )


def _is_tool_choice_error(failure: Any) -> bool:
    text = str(failure).lower() if failure is not None else ""
    return "tool_choice" in text or "tool choice" in text or "allowed_tools" in text


def _is_auth_error(failure: Any) -> bool:
    text = str(failure).lower() if failure is not None else ""
    return any(
        marker in text
        for marker in (
            "401",
            "unauthorized",
            "invalid_api_key",
            "api_key_invalid",
            "authentication",
            "permission_denied",
        )
    )


def _summarize_error_brief(failure: Any, timeout_s: float = 14.0) -> str:
    if isinstance(failure, (asyncio.TimeoutError, TimeoutError)):
        return f"timeout after {timeout_s:.0f}s"
    text = str(failure).strip() if failure is not None else "unknown error"
    lowered = text.lower()
    if _is_token_or_context_error(failure):
        return "token/context limit hit"
    if "429" in lowered or "rate limit" in lowered or "ratelimit" in lowered or "too many requests" in lowered:
        return "rate limit (429)"
    if "quota" in lowered or "resource_exhausted" in lowered or "402" in lowered or "credits" in lowered:
        return "quota/credits exhausted"
    if _is_auth_error(failure):
        return "authentication/permission error"
    if "empty" in lowered and "response" in lowered:
        return "empty/no-action response"
    if "503" in lowered or "overloaded" in lowered or "unavailable" in lowered:
        return "provider overloaded/503"
    first_line = text.splitlines()[0] if text else "provider error"
    return first_line[:110] + ("..." if len(first_line) > 110 else "")


def _cooldown_for_error(failure: Any, default_cooldown: float) -> float:
    if default_cooldown < 15.0:
        return default_cooldown
    if _is_auth_error(failure):
        return max(default_cooldown, 300.0)
    text = str(failure).lower() if failure is not None else ""
    if any(tok in text for tok in ("quota", "402", "credits", "insufficient_quota")):
        return max(default_cooldown, 180.0)
    if _is_token_or_context_error(failure):
        return min(default_cooldown, 15.0)
    if any(tok in text for tok in ("429", "resource_exhausted", "rate limit", "ratelimit", "too many requests")):
        return max(default_cooldown, 60.0)
    return default_cooldown


def _has_actionable_content(response: Any) -> bool:
    """Validate that a ModelResponse carries at least one tool call or non-empty text."""
    if not isinstance(response, BaseModelResponse):
        return response is not None
    parts = getattr(response, "parts", None) or []
    for part in parts:
        if isinstance(part, ToolCallPart):
            return True
        if isinstance(part, TextPart) and (part.content or "").strip():
            return True
    return False


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 0:
        return ""
    marker = "\n...[truncated]...\n"
    if max_chars <= len(marker) + 4:
        return cleaned[:max_chars]
    avail = max_chars - len(marker)
    head = max(1, int(avail * 0.4))
    tail = max(1, avail - head)
    return f"{cleaned[:head]}{marker}{cleaned[-tail:]}"


def _extract_url_from_text(text: str) -> str:
    match = re.search(r"https?://[^\s'\"\\<>\]\)]+", text or "")
    if match:
        return match.group(0).rstrip(".,);]")[:200]
    return ""


def _strip_images_from_content(content: Any) -> Any:
    if isinstance(content, BinaryContent) and content.is_image:
        return "[Screenshot omitted for model compatibility]"
    if isinstance(content, (list, tuple)):
        stripped = [
            "[Screenshot omitted for model compatibility]" if (isinstance(item, BinaryContent) and item.is_image) else item
            for item in content
        ]
        return tuple(stripped) if isinstance(content, tuple) else stripped
    return content


def _strip_images_in_messages(messages: Sequence[ModelMessage], keep_latest_images: int = 0) -> List[ModelMessage]:
    out = list(messages)
    seen_images = 0
    for idx in range(len(out) - 1, -1, -1):
        msg = out[idx]
        if not isinstance(msg, ModelRequest):
            continue
        new_parts = []
        changed = False
        for part in msg.parts:
            if isinstance(part, (ToolReturnPart, UserPromptPart)):
                if isinstance(part.content, BinaryContent) and part.content.is_image:
                    seen_images += 1
                    if seen_images > keep_latest_images:
                        new_parts.append(replace(part, content=_strip_images_from_content(part.content)))
                        changed = True
                        continue
                elif isinstance(part.content, (list, tuple)):
                    has_img = any(isinstance(c, BinaryContent) and c.is_image for c in part.content)
                    if has_img:
                        seen_images += 1
                        if seen_images > keep_latest_images:
                            new_parts.append(replace(part, content=_strip_images_from_content(part.content)))
                            changed = True
                            continue
            new_parts.append(part)
        if changed:
            out[idx] = replace(msg, parts=new_parts)
    return out


def _estimate_messages_chars(messages: Sequence[ModelMessage]) -> int:
    total = 0
    for msg in messages:
        if getattr(msg, "instructions", None):
            total += len(str(msg.instructions))
        for part in getattr(msg, "parts", ()) or ():
            if isinstance(part, ToolCallPart):
                total += len(part.tool_name) + len(str(part.args))
            elif isinstance(part, ToolReturnPart):
                content = part.content
                if isinstance(content, (list, tuple)):
                    for item in content:
                        total += 4800 if isinstance(item, BinaryContent) else len(str(item))
                elif isinstance(content, BinaryContent):
                    total += 4800
                else:
                    total += len(str(content))
            else:
                content = getattr(part, "content", "")
                if isinstance(content, (list, tuple)):
                    for item in content:
                        total += 4800 if isinstance(item, BinaryContent) else len(str(item))
                elif isinstance(content, BinaryContent):
                    total += 4800
                else:
                    total += len(str(content))
    return total


class ExecutionHandoffHistory:
    """Stores structured step history and model transitions so switched models resume without restarting."""

    def __init__(
        self,
        task_goal: str = "",
        run_key: Optional[str] = None,
        persist_to_db: bool = False,
        max_stored_steps: int = 120,
    ):
        self.task_goal = (task_goal or "").strip()
        self.run_key = run_key or f"run_{uuid.uuid4().hex[:12]}"
        self.persist_to_db = persist_to_db
        self.max_stored_steps = max_stored_steps
        self.steps: List[Dict[str, Any]] = []
        self.switches: List[Dict[str, Any]] = []
        self.last_url: str = ""
        self._recorded_response_count: int = 0
        self._last_recorded_turn_has_outcome: bool = False

    def ingest_messages(
        self,
        messages: Sequence[ModelMessage],
        active_provider: str,
        active_model: str,
    ):
        if not messages:
            return

        if not self.task_goal and isinstance(messages[0], ModelRequest):
            for part in messages[0].parts:
                if isinstance(part, UserPromptPart) and isinstance(part.content, str) and part.content.strip():
                    self.task_goal = part.content.strip()[:800]
                    break

        response_indices = [idx for idx, msg in enumerate(messages) if isinstance(msg, ModelResponse)]
        if not response_indices:
            return

        for resp_idx_num, msg_idx in enumerate(response_indices):
            msg = messages[msg_idx]
            assert isinstance(msg, ModelResponse)
            next_msg = messages[msg_idx + 1] if msg_idx + 1 < len(messages) else None
            outcome_summary, url_found = self._summarize_following_request(next_msg)
            if url_found:
                self.last_url = url_found

            if resp_idx_num < self._recorded_response_count:
                # Update outcome for the last recorded step if its tool return arrived after we recorded the response.
                if (
                    resp_idx_num == len(response_indices) - 1
                    and self.steps
                    and outcome_summary
                    and not self._last_recorded_turn_has_outcome
                ):
                    self.steps[-1]["outcome"] = outcome_summary
                    if url_found:
                        self.steps[-1]["url"] = url_found
                    self._last_recorded_turn_has_outcome = True
                continue

            action_summary = self._summarize_response(msg)
            provider_used = active_provider
            model_used = msg.model_name or active_model
            if msg.provider_name and "google" in msg.provider_name.lower():
                provider_used = "gemini"
            entry = {
                "step": len(self.steps) + 1,
                "provider": provider_used,
                "model": model_used,
                "action": action_summary,
                "outcome": outcome_summary,
                "url": url_found or self.last_url,
                "ts": round(time.time(), 2),
            }
            self.steps.append(entry)
            if len(self.steps) > self.max_stored_steps:
                self.steps = self.steps[-self.max_stored_steps :]
            self._recorded_response_count = resp_idx_num + 1
            self._last_recorded_turn_has_outcome = bool(outcome_summary)

    def record_response(self, response: Any, provider_id: str, model_name: str):
        if not isinstance(response, BaseModelResponse):
            return
        action_summary = self._summarize_response(response)
        entry = {
            "step": len(self.steps) + 1,
            "provider": provider_id,
            "model": getattr(response, "model_name", None) or model_name,
            "action": action_summary,
            "outcome": "",
            "url": self.last_url,
            "ts": round(time.time(), 2),
        }
        self.steps.append(entry)
        if len(self.steps) > self.max_stored_steps:
            self.steps = self.steps[-self.max_stored_steps :]
        self._recorded_response_count += 1
        self._last_recorded_turn_has_outcome = False
        self._persist(provider_id, model_name)

    def record_switch(
        self,
        from_provider: str,
        from_model: str,
        to_provider: str,
        to_model: str,
        reason: str,
        step_number: int,
    ):
        self.switches.append({
            "step": step_number,
            "from_provider": from_provider,
            "from_model": from_model,
            "to_provider": to_provider,
            "to_model": to_model,
            "reason": reason,
            "ts": round(time.time(), 2),
        })
        self._persist(to_provider, to_model)

    def _persist(self, active_provider: str, active_model: str):
        if not self.persist_to_db:
            return
        from core_config.supabase_store import SupabaseStore
        if TaskHistoryDatabase._use_supabase() and SupabaseStore.is_available():
            import threading
            snapshot_kwargs = {
                "run_key": self.run_key,
                "task_text": self.task_goal,
                "active_provider": active_provider,
                "active_model": active_model,
                "steps": list(self.steps),
                "switches": list(self.switches),
            }

            def _bg_persist():
                try:
                    TaskHistoryDatabase.save_handoff_snapshot(**snapshot_kwargs)
                except Exception as persist_err:
                    failover_logger.debug(f"Could not persist handoff snapshot: {persist_err}")

            threading.Thread(target=_bg_persist, daemon=True).start()
            return
        try:
            TaskHistoryDatabase.save_handoff_snapshot(
                run_key=self.run_key,
                task_text=self.task_goal,
                active_provider=active_provider,
                active_model=active_model,
                steps=self.steps,
                switches=self.switches,
            )
        except Exception as persist_err:
            failover_logger.debug(f"Could not persist handoff snapshot: {persist_err}")

    @staticmethod
    def _summarize_response(response: BaseModelResponse) -> str:
        snippets = []
        for part in response.parts:
            if isinstance(part, ToolCallPart):
                args_str = str(part.args)
                snippets.append(f"{part.tool_name}({args_str[:220]})")
            elif isinstance(part, TextPart) and (part.content or "").strip():
                snippets.append(f"text: {part.content.strip()[:160]}")
        return " | ".join(snippets) if snippets else "(action)"

    @staticmethod
    def _summarize_following_request(msg: Optional[ModelMessage]) -> Tuple[str, str]:
        if not isinstance(msg, ModelRequest):
            return "", ""
        outcomes = []
        found_url = ""
        for part in msg.parts:
            if isinstance(part, ToolReturnPart):
                raw = part.model_response_str() if hasattr(part, "model_response_str") else str(part.content)
                url = _extract_url_from_text(raw)
                if url:
                    found_url = url
                outcomes.append(_truncate_text(raw, 360))
            elif isinstance(part, (RetryPromptPart, RetryFeedbackPart)):
                text = part.model_response() if hasattr(part, "model_response") else str(part.content)
                outcomes.append(_truncate_text(text, 240))
            elif isinstance(part, UserPromptPart) and isinstance(part.content, str):
                if "[MODEL HANDOFF HISTORY]" not in part.content:
                    outcomes.append(_truncate_text(part.content, 200))
        return " | ".join(outcomes), found_url

    def format_handoff_context(
        self,
        target_provider: str,
        target_model: str,
        previous_provider: Optional[str] = None,
        previous_model: Optional[str] = None,
        max_steps_to_show: int = 18,
    ) -> str:
        lines = [
            "[MODEL HANDOFF HISTORY — RESUME FROM CURRENT STATE]",
            f"Active model switched to {PROVIDER_LABELS.get(target_provider, target_provider)} ({target_model})"
            + (
                f" after {PROVIDER_LABELS.get(previous_provider, previous_provider)} ({previous_model}) stopped."
                if previous_provider
                else "."
            ),
        ]
        if self.task_goal:
            lines.append(f"Original Task: {self.task_goal[:2500]}")
        if self.last_url:
            lines.append(f"Latest Observed Browser URL: {self.last_url}")
        if self.steps:
            recent = self.steps[-max_steps_to_show:]
            lines.append(f"Completed Steps So Far ({len(self.steps)} total, showing latest {len(recent)}):")
            for st in recent:
                line = f"- Step {st['step']} [{st['provider']}/{st['model']}]: {st['action']}"
                if st.get("outcome"):
                    line += f" -> {st['outcome']}"
                lines.append(line)
        lines.append(
            "CRITICAL CONTINUATION RULE: Continue directly from the current open browser tab, page state, "
            "and persistent Python REPL variables where the previous model stopped. Do NOT restart from step 1 "
            "or repeat already-completed navigation/work."
        )
        return "\n".join(lines)

    def project_messages(
        self,
        messages: Sequence[ModelMessage],
        *,
        target_provider: str,
        target_model: str,
        max_chars: int,
        switched: bool,
        previous_provider: Optional[str] = None,
        previous_model: Optional[str] = None,
        force_compact: bool = False,
        strip_images: bool = False,
    ) -> List[ModelMessage]:
        if not messages:
            return list(messages)

        projected = copy.copy(list(messages))
        if strip_images:
            projected = _strip_images_in_messages(projected, keep_latest_images=0)

        has_prior_turns = any(isinstance(m, ModelResponse) for m in projected)
        est_chars = _estimate_messages_chars(projected)
        needs_compaction = has_prior_turns and (force_compact or est_chars > max_chars)

        if needs_compaction:
            response_indices = [i for i, m in enumerate(projected) if isinstance(m, ModelResponse)]
            keep_turns = 1 if force_compact else 2
            cut_idx = response_indices[-keep_turns] if len(response_indices) >= keep_turns else response_indices[0]
            tail = _strip_images_in_messages(projected[cut_idx:], keep_latest_images=0 if strip_images else 1)

            # Trim overly long tool outputs in tail when compacting for strict token limits.
            per_tool_limit = 2200 if force_compact else 6000
            trimmed_tail: List[ModelMessage] = []
            for m in tail:
                if isinstance(m, ModelRequest):
                    new_parts = []
                    changed = False
                    for p in m.parts:
                        if isinstance(p, ToolReturnPart) and isinstance(p.content, str) and len(p.content) > per_tool_limit:
                            new_parts.append(replace(p, content=_truncate_text(p.content, per_tool_limit)))
                            changed = True
                        elif isinstance(p, ToolReturnPart) and isinstance(p.content, (list, tuple)):
                            has_long = any(isinstance(item, str) and len(item) > per_tool_limit for item in p.content)
                            if has_long:
                                new_list = [
                                    _truncate_text(item, per_tool_limit)
                                    if (isinstance(item, str) and len(item) > per_tool_limit)
                                    else item
                                    for item in p.content
                                ]
                                new_parts.append(
                                    replace(p, content=tuple(new_list) if isinstance(p.content, tuple) else new_list)
                                )
                                changed = True
                            else:
                                new_parts.append(p)
                        else:
                            new_parts.append(p)
                    trimmed_tail.append(replace(m, parts=new_parts) if changed else m)
                else:
                    trimmed_tail.append(m)

            handoff_text = self.format_handoff_context(
                target_provider=target_provider,
                target_model=target_model,
                previous_provider=previous_provider,
                previous_model=previous_model,
            )
            if cut_idx == 0:
                return [ModelRequest(parts=[UserPromptPart(handoff_text)]), *trimmed_tail]
            head = projected[0]
            if isinstance(head, ModelRequest) and not any(isinstance(p, ToolReturnPart) for p in head.parts):
                head_parts = [
                    p
                    for p in head.parts
                    if not (
                        isinstance(p, UserPromptPart)
                        and isinstance(p.content, str)
                        and "[MODEL HANDOFF HISTORY" in p.content
                    )
                ]
                new_head = replace(head, parts=[*head_parts, UserPromptPart(handoff_text)])
                return [new_head, *trimmed_tail]
            return [head, ModelRequest(parts=[UserPromptPart(handoff_text)]), *trimmed_tail]

        if switched and has_prior_turns:
            handoff_text = self.format_handoff_context(
                target_provider=target_provider,
                target_model=target_model,
                previous_provider=previous_provider,
                previous_model=previous_model,
                max_steps_to_show=10,
            )
            last_msg = projected[-1]
            if isinstance(last_msg, ModelRequest):
                filtered_parts = [
                    p
                    for p in last_msg.parts
                    if not (
                        isinstance(p, UserPromptPart)
                        and isinstance(p.content, str)
                        and "[MODEL HANDOFF HISTORY" in p.content
                    )
                ]
                projected[-1] = replace(last_msg, parts=[*filtered_parts, UserPromptPart(handoff_text)])
            else:
                projected.append(ModelRequest(parts=[UserPromptPart(handoff_text)]))

        return projected


@dataclass
class ProviderSlot:
    provider_id: str
    model: Any
    model_name: str = ""
    label: str = ""
    timeout_s: float = 14.0
    max_context_chars: int = 80_000
    supports_images: bool = True
    fallback_models: List[Tuple[str, Any]] = field(default_factory=list)
    cooldown_until: float = 0.0
    last_error: str = ""
    consecutive_failures: int = 0
    submodel_index: int = 0

    def __post_init__(self):
        if not self.model_name:
            self.model_name = _model_label(self.model, self.provider_id)
        if not self.label:
            self.label = PROVIDER_LABELS.get(self.provider_id, self.provider_id.title())
        if not self.fallback_models:
            self.fallback_models = [(self.model_name, self.model)]

    def current_candidate(self) -> Tuple[str, Any]:
        idx = self.submodel_index % len(self.fallback_models)
        return self.fallback_models[idx]

    def is_available(self, now_ts: Optional[float] = None) -> bool:
        now_val = time.monotonic() if now_ts is None else now_ts
        return now_val >= self.cooldown_until


class ResilientModelBridge(WrapperModel):
    def __init__(
        self,
        primary_engine: Any = None,
        secondary_engine: Any = None,
        turnaround_limit: float = 14.0,
        status_broadcaster: Optional[Callable[[str], None]] = None,
        primary_cooldown_s: float = 20.0,
        *,
        tertiary_engine: Any = None,
        providers: Optional[List[ProviderSlot]] = None,
        event_broadcaster: Optional[Callable[[Dict[str, Any]], None]] = None,
        stop_event: Optional[asyncio.Event] = None,
        task_goal: str = "",
        persist_history: bool = False,
        exhaustion_backoff_s: float = 0.0,
        dynamic_context_hook: Optional[Callable[[], Optional[str]]] = None,
    ):
        if providers:
            slot_list = list(providers)
        else:
            slot_list = []
            if primary_engine is not None:
                slot_list.append(
                    ProviderSlot(
                        provider_id="gemini",
                        model=primary_engine,
                        model_name=_model_label(primary_engine, DEFAULT_GEMINI_MODEL),
                        timeout_s=turnaround_limit,
                        max_context_chars=220_000,
                    )
                )
            if secondary_engine is not None:
                slot_list.append(
                    ProviderSlot(
                        provider_id="groq",
                        model=secondary_engine,
                        model_name=_model_label(secondary_engine, DEFAULT_GROQ_MODEL),
                        timeout_s=turnaround_limit,
                        max_context_chars=24_000,
                    )
                )
            if tertiary_engine is not None:
                slot_list.append(
                    ProviderSlot(
                        provider_id="openrouter",
                        model=tertiary_engine,
                        model_name=_model_label(tertiary_engine, DEFAULT_OPENROUTER_MODELS[0]),
                        timeout_s=max(turnaround_limit, 28.0),
                        max_context_chars=60_000,
                    )
                )

        if not slot_list:
            raise ValueError("ResilientModelBridge requires at least one provider engine.")

        super().__init__(slot_list[0].model)
        self.providers: List[ProviderSlot] = slot_list
        self.primary_engine = slot_list[0].model
        self.secondary_engine = slot_list[1].model if len(slot_list) > 1 else None
        self.tertiary_engine = slot_list[2].model if len(slot_list) > 2 else None
        self.turnaround_limit = turnaround_limit
        self.status_broadcaster = status_broadcaster
        self.event_broadcaster = event_broadcaster
        self.primary_cooldown_s = primary_cooldown_s
        self.stop_event = stop_event
        self.exhaustion_backoff_s = exhaustion_backoff_s
        self.dynamic_context_hook = dynamic_context_hook

        self._active_index: int = 0
        self._last_succeeded_provider: Optional[str] = None
        self._last_succeeded_model: Optional[str] = None
        self._initial_event_emitted: bool = False
        self.switch_count: int = 0
        self.active_tier: str = slot_list[0].provider_id
        self.active_model_name: str = slot_list[0].model_name
        self.handoff_history = ExecutionHandoffHistory(
            task_goal=task_goal,
            persist_to_db=persist_history,
        )

    @property
    def _primary_cooldown_until(self) -> float:
        return self.providers[0].cooldown_until if self.providers else 0.0

    @_primary_cooldown_until.setter
    def _primary_cooldown_until(self, value: float):
        if self.providers:
            self.providers[0].cooldown_until = value

    def _broadcast(self, announcement: str):
        failover_logger.info(announcement)
        if self.status_broadcaster:
            try:
                self.status_broadcaster(announcement)
            except Exception:
                pass

    def _emit_model_event(
        self,
        *,
        status: str,
        slot: ProviderSlot,
        model_name: str,
        text: str,
        previous_slot: Optional[ProviderSlot] = None,
        previous_model: Optional[str] = None,
        reason: str = "",
    ):
        payload: Dict[str, Any] = {
            "type": "model_status",
            "status": status,
            "provider": slot.provider_id,
            "provider_label": slot.label,
            "model": model_name,
            "switch_count": self.switch_count,
            "step": len(self.handoff_history.steps) + 1,
            "text": text,
        }
        if previous_slot is not None:
            payload["previous_provider"] = previous_slot.provider_id
            payload["previous_provider_label"] = previous_slot.label
            payload["previous_model"] = previous_model or previous_slot.model_name
        if reason:
            payload["reason"] = reason

        failover_logger.info(text)
        if self.event_broadcaster:
            try:
                self.event_broadcaster(payload)
            except Exception:
                pass
        elif self.status_broadcaster:
            try:
                self.status_broadcaster(text)
            except Exception:
                pass

    def get_active_info(self) -> Dict[str, Any]:
        slot = self.providers[self._active_index]
        return {
            "provider": slot.provider_id,
            "provider_label": slot.label,
            "model": self.active_model_name or slot.model_name,
            "switch_count": self.switch_count,
        }

    def prepare_messages(
        self,
        messages: List[ModelMessage],
        model_request_parameters: Optional[ModelRequestParameters] = None,
    ) -> List[ModelMessage]:
        # Each provider slot has its own profile, so message preparation runs per candidate in _call_single_model.
        return messages

    def prepare_request(
        self,
        model_settings: Optional[ModelSettings],
        model_request_parameters: ModelRequestParameters,
    ) -> Tuple[Optional[ModelSettings], ModelRequestParameters]:
        return model_settings, model_request_parameters

    def customize_request_parameters(self, model_request_parameters: ModelRequestParameters) -> ModelRequestParameters:
        return model_request_parameters

    def _select_candidate_indices(self, now_ts: float) -> List[int]:
        """Return provider indices ordered by priority among available peers, then soonest cooldown."""
        n = len(self.providers)
        available: List[int] = []
        cooled_down: List[int] = []

        # Prefer highest-priority available provider so temporary failovers upgrade back once cooldown elapses.
        for idx in range(n):
            slot = self.providers[idx]
            if slot.is_available(now_ts):
                available.append(idx)
            else:
                cooled_down.append(idx)

        cooled_down.sort(key=lambda idx: self.providers[idx].cooldown_until)
        return available + cooled_down

    @staticmethod
    def _is_text_only_model_name(model_name: str) -> bool:
        lowered = (model_name or "").lower()
        return any(hint in lowered for hint in _TEXT_ONLY_MODEL_HINTS)

    async def _call_single_model(
        self,
        slot: ProviderSlot,
        model_name: str,
        model_obj: Any,
        message_sequence: List[ModelMessage],
        tuning_params: Optional[ModelSettings],
        call_parameters: ModelRequestParameters,
        *,
        switched: bool,
        previous_slot: Optional[ProviderSlot],
        previous_model: Optional[str],
        force_compact: bool = False,
        strip_images: bool = False,
        drop_tool_choice: bool = False,
    ) -> ModelResponse:
        effective_strip_images = strip_images or not slot.supports_images or self._is_text_only_model_name(model_name)
        projected_messages = self.handoff_history.project_messages(
            message_sequence,
            target_provider=slot.provider_id,
            target_model=model_name,
            max_chars=slot.max_context_chars,
            switched=switched,
            previous_provider=previous_slot.provider_id if previous_slot else None,
            previous_model=previous_model,
            force_compact=force_compact,
            strip_images=effective_strip_images,
        )
        sanitized_params = _sanitize_settings_for_provider(
            slot.provider_id,
            tuning_params,
            drop_tool_choice=drop_tool_choice,
        )
        if slot.provider_id == "gemini" and isinstance(sanitized_params, dict):
            profile = getattr(model_obj, "profile", None)
            if isinstance(profile, dict) and profile.get("supports_thinking") is False:
                sanitized_params = {k: v for k, v in sanitized_params.items() if k != "thinking"}  # type: ignore[assignment]
            elif (
                type(model_obj).__name__ == "GoogleModel"
                and not ConfigRegistry.lookup_secret("AGENT_REASONING")
                and ConfigRegistry.lookup_secret("AGENT_FAST_THINKING") != "0"
            ):
                lower_model = (model_name or "").lower()
                supports_minimal = (
                    (isinstance(profile, dict) and bool(profile.get("google_supports_minimal_thinking_level")))
                    or "gemini-3" in lower_model
                    or "flash-lite" in lower_model
                )
                req_thinking = sanitized_params.get("thinking")
                if req_thinking == "medium":
                    sanitized_params = {
                        **sanitized_params,
                        "thinking": "minimal" if supports_minimal else "low",
                    }  # type: ignore[assignment]
                elif req_thinking == "minimal" and not supports_minimal:
                    sanitized_params = {
                        **sanitized_params,
                        "thinking": "low",
                    }  # type: ignore[assignment]

        # Run model-specific message preparation if the model is a Pydantic AI Model (avoid calling twice on stubs).
        prepared_params = call_parameters
        if prepared_params is not None and hasattr(model_obj, "customize_request_parameters"):
            try:
                prepared_params = model_obj.customize_request_parameters(prepared_params)
            except Exception:
                prepared_params = call_parameters
        prepared_messages = projected_messages
        if prepared_params is not None and hasattr(model_obj, "prepare_messages"):
            try:
                prepared_messages = model_obj.prepare_messages(projected_messages, prepared_params)
            except Exception:
                prepared_messages = projected_messages

        verdict = await asyncio.wait_for(
            model_obj.request(prepared_messages, sanitized_params, prepared_params),
            timeout=slot.timeout_s,
        )
        if not _has_actionable_content(verdict):
            raise RuntimeError(f"{slot.label} ({model_name}) returned an empty response with no tool call or text.")
        return verdict

    async def _invoke_slot_with_repairs(
        self,
        slot: ProviderSlot,
        message_sequence: List[ModelMessage],
        tuning_params: Optional[ModelSettings],
        call_parameters: ModelRequestParameters,
        *,
        switched: bool,
        previous_slot: Optional[ProviderSlot],
        previous_model: Optional[str],
        force_compact: bool = False,
    ) -> Tuple[str, Any, ModelResponse]:
        from core_config.environment_loader import is_serverless_environment

        total_candidates = len(slot.fallback_models)
        submodel_cap = 2 if (is_serverless_environment() and len(self.providers) > 1) else 4
        max_submodel_tries = min(total_candidates, submodel_cap) if total_candidates > 1 else 1
        last_err: Optional[Exception] = None

        for offset in range(max_submodel_tries):
            cand_idx = (slot.submodel_index + offset) % total_candidates
            cand_name, cand_model = slot.fallback_models[cand_idx]
            compact_flag = force_compact
            strip_img_flag = False
            drop_tc_flag = False

            for repair_attempt in range(4):
                try:
                    verdict = await self._call_single_model(
                        slot,
                        cand_name,
                        cand_model,
                        message_sequence,
                        tuning_params,
                        call_parameters,
                        switched=switched,
                        previous_slot=previous_slot,
                        previous_model=previous_model,
                        force_compact=compact_flag,
                        strip_images=strip_img_flag,
                        drop_tool_choice=drop_tc_flag,
                    )
                    slot.submodel_index = cand_idx
                    slot.model = cand_model
                    slot.model_name = cand_name
                    return cand_name, cand_model, verdict
                except Exception as exc:
                    last_err = exc
                    if not compact_flag and _is_token_or_context_error(exc) and len(message_sequence) > 1:
                        compact_flag = True
                        self._broadcast(
                            f"[History] {slot.label} ({cand_name}) hit token/context limit; compacting prior steps into handoff summary and retrying..."
                        )
                        continue
                    if not strip_img_flag and _is_image_unsupported_error(exc):
                        strip_img_flag = True
                        self._broadcast(
                            f"[Failover] {slot.label} ({cand_name}) rejected image attachment; retrying with text-only history..."
                        )
                        continue
                    if not drop_tc_flag and _is_tool_choice_error(exc):
                        drop_tc_flag = True
                        self._broadcast(
                            f"[Failover] {slot.label} ({cand_name}) rejected forced tool_choice; retrying with auto..."
                        )
                        continue
                    break

            if _is_auth_error(last_err):
                break
            if offset + 1 < max_submodel_tries:
                next_name = slot.fallback_models[(slot.submodel_index + offset + 1) % total_candidates][0]
                self._broadcast(
                    f"[Failover] {slot.label} sub-model {cand_name} failed ({_summarize_error_brief(last_err, slot.timeout_s)}); trying {next_name}..."
                )

        assert last_err is not None
        raise last_err

    def _activate_slot(self, idx: int, model_name: str, model_obj: Any):
        slot = self.providers[idx]
        slot.cooldown_until = 0.0
        slot.consecutive_failures = 0
        slot.last_error = ""
        slot.model = model_obj
        slot.model_name = model_name
        self._active_index = idx
        self.wrapped = model_obj
        self.active_tier = slot.provider_id
        self.active_model_name = model_name

    async def request(
        self,
        message_sequence: List[ModelMessage],
        tuning_params: Optional[ModelSettings],
        call_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        if self.stop_event is not None and self.stop_event.is_set():
            raise asyncio.CancelledError("Task stopped by user.")

        now_ts = time.monotonic()
        current_slot = self.providers[self._active_index]
        self.handoff_history.ingest_messages(
            message_sequence,
            active_provider=current_slot.provider_id,
            active_model=self.active_model_name or current_slot.model_name,
        )

        if not self._initial_event_emitted:
            self._initial_event_emitted = True
            start_idx = self._select_candidate_indices(now_ts)[0]
            start_slot = self.providers[start_idx]
            start_name, start_model = start_slot.current_candidate()
            self._activate_slot(start_idx, start_name, start_model)
            self._emit_model_event(
                status="active",
                slot=start_slot,
                model_name=start_name,
                text=f"🤖 [Model Active] {start_slot.label} ({start_name}) — starting execution",
            )

        errors: List[Tuple[str, str, float, Exception]] = []
        auth_failed_indices: set[int] = set()
        max_rounds = 2 if self.exhaustion_backoff_s > 0 else 1

        effective_messages = message_sequence
        if self.dynamic_context_hook is not None and message_sequence:
            try:
                live_notice = self.dynamic_context_hook()
            except Exception:
                live_notice = None
            if live_notice:
                effective_messages = list(message_sequence)
                last_msg = effective_messages[-1]
                if isinstance(last_msg, ModelRequest):
                    effective_messages[-1] = replace(
                        last_msg,
                        parts=[*last_msg.parts, UserPromptPart(live_notice)],
                    )
                else:
                    effective_messages.append(ModelRequest(parts=[UserPromptPart(live_notice)]))

        for round_num in range(max_rounds):
            now_ts = time.monotonic()
            candidate_indices = self._select_candidate_indices(now_ts)
            if round_num > 0:
                non_auth_indices = [i for i in candidate_indices if i not in auth_failed_indices]
                if non_auth_indices:
                    candidate_indices = non_auth_indices

            # In round 0, avoid retrying a provider that is currently in cooldown if at least one available provider exists,
            # EXCEPT when all available providers fail in this request we still try cooled-down non-auth providers as backup.
            for idx in candidate_indices:
                if self.stop_event is not None and self.stop_event.is_set():
                    raise asyncio.CancelledError("Task stopped by user.")

                slot = self.providers[idx]
                prev_slot = self.providers[self._active_index] if self._active_index != idx else None
                switched_from_prior = (
                    self._last_succeeded_provider is not None and self._last_succeeded_provider != slot.provider_id
                ) or (prev_slot is not None and bool(self.handoff_history.steps))

                prior_provider_slot = (
                    next((p for p in self.providers if p.provider_id == self._last_succeeded_provider), prev_slot)
                    if self._last_succeeded_provider
                    else prev_slot
                )
                prior_model_name = self._last_succeeded_model or (prev_slot.model_name if prev_slot else None)

                try:
                    used_name, used_model, verdict = await self._invoke_slot_with_repairs(
                        slot,
                        effective_messages,
                        tuning_params,
                        call_parameters,
                        switched=switched_from_prior,
                        previous_slot=prior_provider_slot,
                        previous_model=prior_model_name,
                        force_compact=round_num > 0,
                    )

                    old_idx = self._active_index
                    had_failover = idx != old_idx or bool(errors)
                    old_slot = self.providers[old_idx]
                    old_model = self.active_model_name or old_slot.model_name
                    self._activate_slot(idx, used_name, used_model)

                    if had_failover and (old_slot.provider_id != slot.provider_id or errors):
                        self.switch_count += 1
                        if len(errors) > 1:
                            brief = "; ".join(f"{lbl}: {_summarize_error_brief(err, err_to)}" for lbl, _, err_to, err in errors)
                        elif errors:
                            brief = _summarize_error_brief(errors[0][3], errors[0][2])
                        elif idx < old_idx:
                            brief = "primary provider recovered"
                        else:
                            brief = "cooldown failover"
                        step_no = len(self.handoff_history.steps) + 1
                        self.handoff_history.record_switch(
                            from_provider=old_slot.provider_id,
                            from_model=old_model,
                            to_provider=slot.provider_id,
                            to_model=used_name,
                            reason=brief,
                            step_number=step_no,
                        )
                        self._emit_model_event(
                            status="switched",
                            slot=slot,
                            model_name=used_name,
                            previous_slot=old_slot,
                            previous_model=old_model,
                            reason=brief,
                            text=(
                                f"🔄 [Model Switch #{self.switch_count}] {old_slot.label} ({old_model}) stopped "
                                f"({brief}) ➔ Continuing with {slot.label} ({used_name}) from step {step_no}"
                            ),
                        )

                    self._last_succeeded_provider = slot.provider_id
                    self._last_succeeded_model = used_name
                    self.handoff_history.record_response(verdict, slot.provider_id, used_name)
                    return verdict

                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    cooldown_s = _cooldown_for_error(exc, self.primary_cooldown_s)
                    slot.cooldown_until = time.monotonic() + cooldown_s
                    slot.consecutive_failures += 1
                    slot.last_error = _summarize_error_brief(exc, slot.timeout_s)
                    if _is_auth_error(exc):
                        auth_failed_indices.add(idx)
                    errors.append((slot.label, slot.model_name, slot.timeout_s, exc))

                    now_after = time.monotonic()
                    next_candidates = [
                        self.providers[c]
                        for c in self._select_candidate_indices(now_after)
                        if c != idx and self.providers[c].is_available(now_after)
                    ]
                    if next_candidates:
                        nxt = next_candidates[0]
                        self._broadcast(
                            f"[Failover] {slot.label} ({slot.model_name}) fault ({slot.last_error}); switching to fallback {nxt.label} ({nxt.model_name})..."
                        )
                    else:
                        self._broadcast(
                            f"[Failover] {slot.label} ({slot.model_name}) fault ({slot.last_error})."
                        )

            if round_num + 1 < max_rounds and self.exhaustion_backoff_s > 0:
                non_auth_present = any(not _is_auth_error(err) for _, _, _, err in errors)
                if not non_auth_present:
                    break
                wait_s = min(self.exhaustion_backoff_s, 8.0)
                self._broadcast(
                    f"[Failover] All providers temporarily hit limits; waiting {wait_s:.1f}s before recovery attempt..."
                )
                if self.stop_event is not None:
                    try:
                        await asyncio.wait_for(self.stop_event.wait(), timeout=wait_s)
                        raise asyncio.CancelledError("Task stopped by user.")
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(wait_s)

        detail_lines = "\n".join(f"- {lbl} ({mdl}): {err}" for lbl, mdl, _, err in errors)
        raise RuntimeError(f"All configured AI providers failed on this step:\n{detail_lines}")

    @asynccontextmanager
    async def request_stream(
        self,
        message_sequence: List[ModelMessage],
        tuning_params: Optional[ModelSettings],
        call_parameters: ModelRequestParameters,
        execution_context: Any = None,
    ):
        now_ts = time.monotonic()
        candidate_indices = self._select_candidate_indices(now_ts)
        last_fault: Optional[Exception] = None

        for idx in candidate_indices:
            slot = self.providers[idx]
            cand_name, cand_model = slot.current_candidate()
            sanitized_params = _sanitize_settings_for_provider(slot.provider_id, tuning_params)
            effective_strip_images = not slot.supports_images or self._is_text_only_model_name(cand_name)
            projected = self.handoff_history.project_messages(
                message_sequence,
                target_provider=slot.provider_id,
                target_model=cand_name,
                max_chars=slot.max_context_chars,
                switched=(idx != self._active_index and bool(self.handoff_history.steps)),
                previous_provider=self.providers[self._active_index].provider_id,
                previous_model=self.active_model_name,
                strip_images=effective_strip_images,
            )
            prepared_params = call_parameters
            if prepared_params is not None and hasattr(cand_model, "customize_request_parameters"):
                try:
                    prepared_params = cand_model.customize_request_parameters(prepared_params)
                except Exception:
                    prepared_params = call_parameters
            prepared_messages = projected
            if prepared_params is not None and hasattr(cand_model, "prepare_messages"):
                try:
                    prepared_messages = cand_model.prepare_messages(projected, prepared_params)
                except Exception:
                    prepared_messages = projected

            stream_entered = False
            try:
                async with cand_model.request_stream(
                    prepared_messages, sanitized_params, prepared_params, execution_context
                ) as stream_conduit:
                    stream_entered = True
                    if idx != self._active_index:
                        old_slot = self.providers[self._active_index]
                        self.switch_count += 1
                        self._activate_slot(idx, cand_name, cand_model)
                        self._emit_model_event(
                            status="switched",
                            slot=slot,
                            model_name=cand_name,
                            previous_slot=old_slot,
                            reason="stream failover",
                            text=f"🔄 [Model Switch #{self.switch_count}] Stream switched to {slot.label} ({cand_name})",
                        )
                    yield stream_conduit
                    return
            except Exception as fault_stream:
                if stream_entered:
                    raise
                last_fault = fault_stream
                slot.cooldown_until = time.monotonic() + _cooldown_for_error(fault_stream, self.primary_cooldown_s)
                self._broadcast(f"[Failover] Stream fault on {slot.label} ({cand_name}): {_summarize_error_brief(fault_stream)}")

        if last_fault is not None:
            raise last_fault
        raise RuntimeError("No streaming model available.")


_ASYNC_LOOP_PROVIDER_CACHE: "weakref.WeakKeyDictionary[Any, Dict[Tuple[Any, ...], Any]]" = (
    weakref.WeakKeyDictionary()
)
_SYNC_CLIENT_CACHE_LOCK = threading.Lock()
_SYNC_CLIENT_CACHE: Dict[Tuple[Any, ...], Any] = {}


def _is_unmocked_type(cls: Any) -> bool:
    return (
        isinstance(cls, type)
        and getattr(cls, "_mock_name", None) is None
        and getattr(cls, "__module__", "").startswith(("google.", "openai", "pydantic_ai."))
    )


def _get_cached_async_provider(key: Tuple[Any, ...], factory: Callable[[], Any], check_cls: Any) -> Any:
    if not _is_unmocked_type(check_cls):
        return factory()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return factory()
    bucket = _ASYNC_LOOP_PROVIDER_CACHE.get(loop)
    if bucket is None:
        bucket = {}
        _ASYNC_LOOP_PROVIDER_CACHE[loop] = bucket
    cached = bucket.get(key)
    if cached is not None:
        return cached
    created = factory()
    if len(bucket) >= 24:
        bucket.clear()
    bucket[key] = created
    return created


def _get_cached_sync_client(key: Tuple[Any, ...], factory: Callable[[], Any], check_cls: Any) -> Any:
    if not _is_unmocked_type(check_cls):
        return factory()
    with _SYNC_CLIENT_CACHE_LOCK:
        cached = _SYNC_CLIENT_CACHE.get(key)
        if cached is not None:
            return cached
        created = factory()
        if len(_SYNC_CLIENT_CACHE) >= 24:
            _SYNC_CLIENT_CACHE.clear()
        _SYNC_CLIENT_CACHE[key] = created
        return created


def _build_fast_google_model(
    api_key: str,
    *,
    max_retries: int = 0,
    model_name: str = DEFAULT_GEMINI_MODEL,
    thinking: Optional[str] = None,
) -> Any:
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.providers.google import GoogleProvider

    settings: Dict[str, Any] = {"max_retries": max_retries}
    if thinking is not None:
        settings["thinking"] = thinking
    provider = _get_cached_async_provider(
        ("google_provider", api_key),
        lambda: GoogleProvider(api_key=api_key),
        GoogleProvider,
    )
    return GoogleModel(
        model_name,
        provider=provider,
        settings=settings,
    )


def _build_gemini_models(
    api_key: str,
    *,
    max_retries: int = 0,
    candidate_names: Sequence[str] = DEFAULT_GEMINI_FALLBACK_MODELS,
    thinking: Optional[str] = None,
) -> List[Tuple[str, Any]]:
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.providers.google import GoogleProvider

    provider = _get_cached_async_provider(
        ("google_provider", api_key),
        lambda: GoogleProvider(api_key=api_key),
        GoogleProvider,
    )
    settings: Dict[str, Any] = {"max_retries": max_retries}
    if thinking is not None:
        settings["thinking"] = thinking
    return [
        (model_id, GoogleModel(model_id, provider=provider, settings=dict(settings)))
        for model_id in candidate_names
    ]


def _build_fast_groq_model(
    api_key: str,
    *,
    timeout: float = 28.0,
    model_name: str = DEFAULT_GROQ_MODEL,
) -> Any:
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    provider = _get_cached_async_provider(
        ("groq_provider", api_key, float(timeout)),
        lambda: OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url="https://api.groq.com/openai/v1",
                api_key=api_key,
                max_retries=0,
                timeout=timeout,
            )
        ),
        AsyncOpenAI,
    )
    return OpenAIChatModel(
        model_name,
        provider=provider,
        profile=compatible_profile(),
    )


def _build_groq_models(
    api_key: str,
    *,
    timeout: float = 28.0,
    candidate_names: Sequence[str] = DEFAULT_GROQ_MODELS,
) -> List[Tuple[str, Any]]:
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    provider = _get_cached_async_provider(
        ("groq_provider", api_key, float(timeout)),
        lambda: OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url="https://api.groq.com/openai/v1",
                api_key=api_key,
                max_retries=0,
                timeout=timeout,
            )
        ),
        AsyncOpenAI,
    )
    profile = compatible_profile()
    return [
        (model_id, OpenAIChatModel(model_id, provider=provider, profile=profile))
        for model_id in candidate_names
    ]


def _build_openrouter_models(
    api_key: str,
    *,
    timeout: float = 28.0,
    candidate_names: Sequence[str] = DEFAULT_OPENROUTER_MODELS,
) -> List[Tuple[str, Any]]:
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    provider = _get_cached_async_provider(
        ("openrouter_provider", api_key, float(timeout)),
        lambda: OpenAIProvider(
            openai_client=AsyncOpenAI(
                base_url="https://openrouter.ai/api/v1",
                api_key=api_key,
                max_retries=0,
                timeout=timeout,
                default_headers={"HTTP-Referer": "http://localhost:5000", "X-Title": "Web Agent"},
            )
        ),
        AsyncOpenAI,
    )
    profile = compatible_profile()
    return [
        (model_id, OpenAIChatModel(model_id, provider=provider, profile=profile))
        for model_id in candidate_names
    ]


def _normalize_explicit_key_list(raw_val: Any) -> List[str]:
    if raw_val is None:
        return []
    if isinstance(raw_val, (list, tuple, set)):
        out: List[str] = []
        for item in raw_val:
            cleaned = str(item or "").strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
        return out
    cleaned = str(raw_val or "").strip()
    return [cleaned] if cleaned else []


def construct_agent_llm(
    on_status_change: Optional[Callable[[str], None]] = None,
    *,
    on_model_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    stop_event: Optional[asyncio.Event] = None,
    task_goal: str = "",
    persist_history: bool = True,
    dynamic_context_hook: Optional[Callable[[], Optional[str]]] = None,
    explicit_keys: Optional[Dict[str, Any]] = None,
    strict_explicit_only: bool = False,
) -> Any:
    if strict_explicit_only:
        key_map = explicit_keys if isinstance(explicit_keys, dict) else {}
        gemini_keys = _normalize_explicit_key_list(key_map.get("gemini"))
        groq_keys = _normalize_explicit_key_list(key_map.get("groq"))
        openrouter_keys = _normalize_explicit_key_list(key_map.get("openrouter"))
        openai_keys = _normalize_explicit_key_list(key_map.get("openai"))
        claude_keys = _normalize_explicit_key_list(key_map.get("anthropic"))
    else:
        gemini_keys = _normalize_explicit_key_list(
            (explicit_keys or {}).get("gemini") if isinstance(explicit_keys, dict) and explicit_keys.get("gemini")
            else ConfigRegistry.lookup_secret("GOOGLE_API_KEY", "GEMINI_API_KEY")
        )
        groq_keys = _normalize_explicit_key_list(
            (explicit_keys or {}).get("groq") if isinstance(explicit_keys, dict) and explicit_keys.get("groq")
            else ConfigRegistry.lookup_secret("GROQ_API_KEY")
        )
        openrouter_keys = _normalize_explicit_key_list(
            (explicit_keys or {}).get("openrouter") if isinstance(explicit_keys, dict) and explicit_keys.get("openrouter")
            else ConfigRegistry.lookup_secret("OPENROUTER_API_KEY")
        )
        openai_keys = _normalize_explicit_key_list(
            (explicit_keys or {}).get("openai") if isinstance(explicit_keys, dict) and explicit_keys.get("openai")
            else ConfigRegistry.lookup_secret("OPENAI_API_KEY")
        )
        claude_keys = _normalize_explicit_key_list(
            (explicit_keys or {}).get("anthropic") if isinstance(explicit_keys, dict) and explicit_keys.get("anthropic")
            else ConfigRegistry.lookup_secret("ANTHROPIC_API_KEY")
        )

    from core_config.environment_loader import is_serverless_environment
    serverless = is_serverless_environment()
    default_latency = 12.0 if serverless else 28.0
    latency_limit = ConfigRegistry.read_numeric_setting("AI_ENGINE_TIMEOUT", default_latency)
    if serverless:
        latency_limit = min(latency_limit, 12.0)

    slots: List[ProviderSlot] = []

    if gemini_keys:
        preferred_gemini = ConfigRegistry.lookup_secret("GEMINI_AGENT_MODEL") or DEFAULT_GEMINI_MODEL
        gemini_candidates = list(dict.fromkeys([preferred_gemini, *DEFAULT_GEMINI_FALLBACK_MODELS]))
        for idx, gemini_credential in enumerate(gemini_keys, start=1):
            gemini_models = _build_gemini_models(
                gemini_credential,
                max_retries=0,
                candidate_names=gemini_candidates,
            )
            label = "Google Gemini" if len(gemini_keys) == 1 else f"Google Gemini #{idx}"
            slots.append(
                ProviderSlot(
                    provider_id="gemini",
                    model=gemini_models[0][1],
                    model_name=gemini_models[0][0],
                    label=label,
                    timeout_s=latency_limit,
                    max_context_chars=220_000,
                    supports_images=True,
                    fallback_models=gemini_models,
                )
            )

    if groq_keys:
        preferred_groq = ConfigRegistry.lookup_secret("GROQ_AGENT_MODEL") or DEFAULT_GROQ_MODEL
        groq_candidates = list(dict.fromkeys([preferred_groq, *DEFAULT_GROQ_MODELS]))
        groq_supports_images = "vision" in preferred_groq.lower() or "vl" in preferred_groq.lower()
        for idx, groq_credential in enumerate(groq_keys, start=1):
            groq_models = _build_groq_models(
                groq_credential,
                timeout=latency_limit,
                candidate_names=groq_candidates,
            )
            label = "Groq" if len(groq_keys) == 1 else f"Groq #{idx}"
            slots.append(
                ProviderSlot(
                    provider_id="groq",
                    model=groq_models[0][1],
                    model_name=groq_models[0][0],
                    label=label,
                    timeout_s=latency_limit,
                    max_context_chars=12_000,
                    supports_images=groq_supports_images,
                    fallback_models=groq_models,
                )
            )

    if openrouter_keys:
        openrouter_timeout = max(latency_limit, 30.0)
        for idx, openrouter_credential in enumerate(openrouter_keys, start=1):
            or_models = _build_openrouter_models(openrouter_credential, timeout=openrouter_timeout)
            label = "OpenRouter" if len(openrouter_keys) == 1 else f"OpenRouter #{idx}"
            slots.append(
                ProviderSlot(
                    provider_id="openrouter",
                    model=or_models[0][1],
                    model_name=or_models[0][0],
                    label=label,
                    timeout_s=openrouter_timeout,
                    max_context_chars=60_000,
                    supports_images=True,
                    fallback_models=or_models,
                )
            )

    if slots:
        return ResilientModelBridge(
            providers=slots,
            turnaround_limit=latency_limit,
            status_broadcaster=on_status_change,
            event_broadcaster=on_model_event,
            stop_event=stop_event,
            task_goal=task_goal,
            persist_history=persist_history,
            exhaustion_backoff_s=5.0,
            dynamic_context_hook=dynamic_context_hook,
        )

    if openai_keys:
        return ChatOpenAI("gpt-4o", api_key=openai_keys[0])
    if claude_keys:
        return ChatAnthropic("claude-sonnet-4-6", api_key=claude_keys[0])

    return None


def analyze_provider_exception(failure_reason: Any) -> Optional[dict]:
    stringified_reason = str(failure_reason) if failure_reason is not None else ""
    lowered_text = stringified_reason.lower()

    quota_exhausted_flag = any(
        token_needle in lowered_text
        for token_needle in ["quota exceeded", "exceeded your current quota", "insufficient_quota", "check quota"]
    )
    rate_boundary_flag = (
        bool(re.search(r"\b429\b", lowered_text))
        or "too many requests" in lowered_text
        or any(token_needle in lowered_text for token_needle in ["rate limit", "ratelimit", "tpm", "rpm", "rpd"])
    )
    resource_depleted_flag = "resource_exhausted" in lowered_text or "exhausted" in lowered_text
    payment_needed_flag = bool(re.search(r"\b402\b", lowered_text)) or any(
        token_needle in lowered_text
        for token_needle in ["payment required", "credit exhausted", "credits", "out of credits"]
    )
    access_forbidden_flag = bool(re.search(r"\b403\b", lowered_text)) and (
        "permission_denied" in lowered_text or "free tier" in lowered_text
    )

    if not (
        quota_exhausted_flag
        or rate_boundary_flag
        or resource_depleted_flag
        or payment_needed_flag
        or access_forbidden_flag
    ):
        return None

    service_provider_title = "AI Service Provider"
    if "openrouter" in lowered_text or "sk-or-v1-" in lowered_text:
        service_provider_title = "OpenRouter"
    elif "gemini" in lowered_text or "google" in lowered_text:
        service_provider_title = "Google Gemini"
    elif "groq" in lowered_text or "gsk_" in lowered_text or "qwen" in lowered_text:
        service_provider_title = "Groq"
    elif "browser_use" in lowered_text or "browser use" in lowered_text:
        service_provider_title = "Browser-Use Cloud"
    elif "openai" in lowered_text or "gpt" in lowered_text:
        service_provider_title = "OpenAI"
    elif "anthropic" in lowered_text or "claude" in lowered_text:
        service_provider_title = "Anthropic Claude"
    elif resource_depleted_flag:
        service_provider_title = "Google Gemini"
    elif payment_needed_flag:
        service_provider_title = "Browser-Use Cloud"

    classification = "rate_limit"
    if payment_needed_flag:
        classification = "credits_exhausted"
    elif access_forbidden_flag:
        classification = "tier_restricted"
    elif quota_exhausted_flag:
        classification = "quota_exhausted"

    return {
        "is_limit": True,
        "provider_title": service_provider_title,
        "category": classification,
        "raw_detail": stringified_reason,
    }


async def execute_dialogue_query(
    prompt_query: str,
    past_conversation: list,
    context_brief: str = "",
    timeout_allowance: float = 12.0,
    *,
    explicit_keys: Optional[Dict[str, Any]] = None,
    strict_explicit_only: bool = False,
    chat_mode: str = "agent",
) -> str:
    is_normal_chat = str(chat_mode or "agent").strip().lower() == "normal"
    effective_brief = "" if is_normal_chat else context_brief
    if is_normal_chat:
        agent_system_prompt = (
            f"You are Gemini, a helpful general-purpose AI assistant. "
            f"Answer the user's question directly, accurately, and naturally like a normal AI chatbot. "
            f"Current local date and time: {datetime.now().strftime('%A, %B %d, %Y %I:%M %p')}."
        )
    elif effective_brief:
        agent_system_prompt = (
            "You are the Web Agent Work assistant. Answer questions STRICTLY about the user's last Web Agent task, "
            "its result/findings, or attached document provided below.\n"
            f"LAST WEB AGENT WORK & RESULT:\n{effective_brief}\n\n"
            "STRICT SCOPE RULES:\n"
            "1. Only answer questions directly related to the Web Agent task/work/result above or any attached document.\n"
            "2. Do NOT answer unrelated general questions (today's date/day, greetings small talk, general coding, math, weather, trivia, etc.).\n"
            "3. If the user asks anything unrelated to the last Web Agent work and result above, reply briefly: "
            "\"I only answer questions about your last Web Agent task and its result. Please switch to **Normal Chatbot** for general questions.\""
        )
    else:
        agent_system_prompt = (
            "You are the Web Agent Work assistant. Currently no Web Agent task or result is attached yet.\n"
            "STRICT SCOPE RULES:\n"
            "1. Do NOT answer general questions (today's date/day, trivia, coding, weather, etc.).\n"
            "2. Reply briefly instructing the user to run a Browser Agent task first (so you have a Web Agent task and result to discuss) "
            "or switch to **Normal Chatbot** for general questions."
        )
    if strict_explicit_only:
        key_map = explicit_keys if isinstance(explicit_keys, dict) else {}
        openrouter_keys = _normalize_explicit_key_list(key_map.get("openrouter"))
        google_keys = _normalize_explicit_key_list(key_map.get("gemini"))
        groq_keys = _normalize_explicit_key_list(key_map.get("groq"))
        openai_keys = _normalize_explicit_key_list(key_map.get("openai"))
        anthropic_keys = _normalize_explicit_key_list(key_map.get("anthropic"))
    else:
        openrouter_keys = _normalize_explicit_key_list(ConfigRegistry.lookup_secret("OPENROUTER_API_KEY"))
        google_keys = _normalize_explicit_key_list(ConfigRegistry.lookup_secret("GOOGLE_API_KEY", "GEMINI_API_KEY"))
        groq_keys = _normalize_explicit_key_list(ConfigRegistry.lookup_secret("GROQ_API_KEY"))
        openai_keys = _normalize_explicit_key_list(ConfigRegistry.lookup_secret("OPENAI_API_KEY"))
        anthropic_keys = _normalize_explicit_key_list(ConfigRegistry.lookup_secret("ANTHROPIC_API_KEY"))

    if not any((openrouter_keys, google_keys, groq_keys, openai_keys, anthropic_keys)):
        raise ValueError("No valid AI credentials located in configuration.")

    clean_history = [
        item for item in (past_conversation or [])
        if isinstance(item, dict) and str(item.get("text", "")).strip()
    ]
    effective_timeout = max(float(timeout_allowance), 5.0)

    def _build_openai_messages() -> list[dict[str, str]]:
        inbound_context: list[dict[str, str]] = []
        if agent_system_prompt:
            inbound_context.append({"role": "system", "content": agent_system_prompt})
        for past_item in clean_history:
            speaker_tag = "user" if past_item.get("role") == "user" else "assistant"
            inbound_context.append({"role": speaker_tag, "content": str(past_item.get("text", ""))})
        inbound_context.append({"role": "user", "content": prompt_query})
        return inbound_context

    def _invoke_openrouter(secret: str) -> str:
        import openai

        remote_client = _get_cached_sync_client(
            ("sync_openrouter", secret, float(effective_timeout)),
            lambda: openai.OpenAI(
                base_url="https://openrouter.ai/api/v1",
                api_key=secret,
                timeout=effective_timeout,
                default_headers={"HTTP-Referer": "http://localhost:5000", "X-Title": "Web Agent"},
            ),
            openai.OpenAI,
        )
        inbound_context = _build_openai_messages()
        candidate_models = [
            "openrouter/free",
            "nvidia/nemotron-3.5-super-vl:free",
            "nvidia/nemotron-3.5-lightning:free",
            "google/gemma-4-31b-it:free",
        ]
        router_fault = None
        for candidate_id in candidate_models:
            try:
                server_verdict = remote_client.chat.completions.create(
                    model=candidate_id,
                    messages=inbound_context,
                    max_tokens=1024,
                    temperature=0.7,
                )
                active_choice = server_verdict.choices[0] if server_verdict.choices else None
                if active_choice is None:
                    continue
                extracted_reply = active_choice.message.content
                if not extracted_reply or not str(extracted_reply).strip():
                    extracted_reply = getattr(active_choice.message, "reasoning", None) or getattr(
                        active_choice.message, "reasoning_content", None
                    )
                if extracted_reply and str(extracted_reply).strip():
                    return str(extracted_reply).strip()
            except Exception as candidate_fault:
                router_fault = candidate_fault
        if router_fault:
            raise router_fault
        raise RuntimeError("OpenRouter returned empty payload")

    def _build_alternating_turns(assistant_tag: str, include_brief: bool = True) -> list[tuple[str, str]]:
        turns: list[tuple[str, str]] = []
        if not is_normal_chat and include_brief and effective_brief:
            turns.append((
                "user",
                "Web Agent Work & Result Context:\n"
                f"{effective_brief}\n\n"
                "Answer ONLY questions about this Web Agent task and result.",
            ))
            turns.append((assistant_tag, "Understood. I will answer strictly about this Web Agent task and result."))
        for past_item in clean_history:
            role = "user" if past_item.get("role") == "user" else assistant_tag
            text = str(past_item.get("text", "")).strip()
            if not text:
                continue
            if not turns and role != "user":
                continue
            if turns and turns[-1][0] == role:
                turns[-1] = (role, f"{turns[-1][1]}\n\n{text}")
            else:
                turns.append((role, text))
        if turns and turns[-1][0] == "user":
            turns[-1] = ("user", f"{turns[-1][1]}\n\n{prompt_query}")
        else:
            turns.append(("user", prompt_query))
        return turns

    def _invoke_gemini(secret: str) -> str:
        from google import genai
        from google.genai import types as genai_types

        remote_client = _get_cached_sync_client(
            ("sync_gemini", secret),
            lambda: genai.Client(api_key=secret),
            genai.Client,
        )
        inbound_context = [
            {"role": role, "parts": [{"text": text}]}
            for role, text in _build_alternating_turns("model", include_brief=True)
        ]

        gemini_fault: Optional[Exception] = None
        for gemini_candidate in [DEFAULT_GEMINI_MODEL, "gemini-3.6-flash", "gemini-3.5-flash", "gemini-flash-lite-latest"]:
            try:
                gen_kwargs: Dict[str, Any] = {
                    "model": gemini_candidate,
                    "contents": inbound_context,
                }
                config_kwargs: Dict[str, Any] = {}
                if agent_system_prompt:
                    config_kwargs["system_instruction"] = agent_system_prompt
                if "gemini-3" in gemini_candidate or "flash-lite" in gemini_candidate:
                    config_kwargs["thinking_config"] = genai_types.ThinkingConfig(thinking_level="MINIMAL")
                if config_kwargs:
                    gen_kwargs["config"] = genai_types.GenerateContentConfig(**config_kwargs)
                gemini_output = remote_client.models.generate_content(**gen_kwargs)
                if gemini_output.text and gemini_output.text.strip():
                    return gemini_output.text.strip()
            except Exception as exc:
                gemini_fault = exc
        if gemini_fault:
            raise gemini_fault
        raise RuntimeError("Gemini model generation failed")

    def _invoke_groq(secret: str) -> str:
        import openai

        remote_client = _get_cached_sync_client(
            ("sync_groq", secret, float(effective_timeout)),
            lambda: openai.OpenAI(
                base_url="https://api.groq.com/openai/v1",
                api_key=secret,
                timeout=effective_timeout,
            ),
            openai.OpenAI,
        )
        inbound_context = _build_openai_messages()
        groq_fault: Optional[Exception] = None
        for groq_candidate in [DEFAULT_GROQ_MODEL, "openai/gpt-oss-120b", "openai/gpt-oss-20b"]:
            try:
                groq_output = remote_client.chat.completions.create(
                    model=groq_candidate,
                    messages=inbound_context,
                    temperature=0.7,
                )
                content = groq_output.choices[0].message.content if groq_output.choices else None
                if content and content.strip():
                    return content.strip()
            except Exception as exc:
                groq_fault = exc
        if groq_fault:
            raise groq_fault
        raise RuntimeError("Groq model generation failed")

    def _invoke_openai(secret: str) -> str:
        import openai

        remote_client = openai.OpenAI(api_key=secret, timeout=effective_timeout)
        inbound_context = _build_openai_messages()
        response = remote_client.chat.completions.create(
            model="gpt-4o",
            messages=inbound_context,
            max_tokens=1024,
            temperature=0.7,
        )
        content = response.choices[0].message.content if response.choices else None
        if content and content.strip():
            return content.strip()
        raise RuntimeError("OpenAI returned empty payload")

    def _invoke_anthropic(secret: str) -> str:
        import anthropic

        remote_client = anthropic.Anthropic(api_key=secret, timeout=effective_timeout)
        system_prompt = agent_system_prompt
        messages = [
            {"role": role, "content": text}
            for role, text in _build_alternating_turns("assistant", include_brief=False)
        ]
        kwargs: Dict[str, Any] = {
            "model": "claude-sonnet-4-6",
            "max_tokens": 1024,
            "messages": messages,
        }
        if system_prompt:
            kwargs["system"] = system_prompt
        response = remote_client.messages.create(**kwargs)
        text_blocks = [getattr(b, "text", "") for b in getattr(response, "content", []) if getattr(b, "text", None)]
        joined = "\n".join(text_blocks).strip()
        if joined:
            return joined
        raise RuntimeError("Anthropic returned empty payload")

    provider_errors: List[str] = []
    if strict_explicit_only or is_normal_chat:
        runners = [
            ("Google Gemini", google_keys, _invoke_gemini),
            ("Groq", groq_keys, _invoke_groq),
            ("OpenRouter", openrouter_keys, _invoke_openrouter),
            ("OpenAI", openai_keys, _invoke_openai),
            ("Anthropic", anthropic_keys, _invoke_anthropic),
        ]
    elif len(effective_brief or "") <= 16_000:
        runners = [
            ("Groq", groq_keys, _invoke_groq),
            ("Google Gemini", google_keys, _invoke_gemini),
            ("OpenRouter", openrouter_keys, _invoke_openrouter),
            ("OpenAI", openai_keys, _invoke_openai),
            ("Anthropic", anthropic_keys, _invoke_anthropic),
        ]
    else:
        runners = [
            ("Google Gemini", google_keys, _invoke_gemini),
            ("Groq", groq_keys, _invoke_groq),
            ("OpenRouter", openrouter_keys, _invoke_openrouter),
            ("OpenAI", openai_keys, _invoke_openai),
            ("Anthropic", anthropic_keys, _invoke_anthropic),
        ]

    for label, secret_list, fn in runners:
        for secret in secret_list:
            try:
                return await asyncio.wait_for(asyncio.to_thread(fn, secret), timeout=effective_timeout)
            except Exception as fault:
                failover_logger.warning(f"{label} routing failed: {fault}")
                provider_errors.append(f"{label}: {fault}")

    raise RuntimeError(
        "All configured AI providers were unreachable or returned errors:\n" + "\n".join(provider_errors)
    )
