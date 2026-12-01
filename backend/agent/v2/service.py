"""V2 agent service — agentic loop with iterative tool calling."""

import asyncio
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from llm import llm_completion, QuotaExceededError, ContentFilteredError, Usage, classify_provider_http_error, is_auto_tool_choice_unsupported_error, strip_thinking_tags
from llm_correlation import llm_correlation_context
from agent_trace_service import (
    agent_trace_context,
    finish_agent_run,
    finish_agent_step,
    redact_trace_value,
    start_agent_run,
    start_agent_step,
    trace_action_for_tool,
    trace_decision_summary,
    trace_ids_from_value,
    trace_stage_for_tool,
)
from llm_resolver import get_effective_llm_config, get_chat_llm_config, resolve_chat_effort, resolve_chat_model_slug, LLMNotConfiguredError, LLMInsufficientBalanceError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from core.logging import get_logger
from database import Chat, ChatItem, MediaItem
from utils.websocket import WebSocketManager

from .conversation import build_messages, response_reserve
from .agent_config import resolve_agent_config
from .llm_options import agent_llm_options
from ..hitl import HumanActionRequired
from .permissions import check_permission_for_call, check_stp_permission, apply_permission, apply_stp_permission
from .prompts import get_system_prompt
from .tools.antigravity_image import AntigravityImageUnresolved
from .tools.bash import get_shell_runtime_name
from .tools_registry import get_tools_schema, get_tool, get_all_tools
from .tools.notepad import format_notepad_for_prompt
from .workspace import get_project_workspace, get_workspace_dir
from .video_settings import normalize_video_chat_settings
from h3_prompt_pair import (
    format_h3_prompt_pair,
    parse_h3_prompt_pair,
    prompt_pair_metadata,
)

log = get_logger(__name__)

# Track active executions to prevent concurrent runs on the same chat
_active_chat_executions: set[int] = set()
_active_chat_tasks: dict[int, asyncio.Task] = {}
_interrupt_flags: dict[int, bool] = {}

def is_execution_active(chat_id: int) -> bool:
    """Check if there's an active agent execution for this chat."""
    return chat_id in _active_chat_executions


def get_active_chat_ids() -> list[int]:
    """Return chat ids with an active agent execution."""
    return sorted(_active_chat_executions)


def get_active_task(chat_id: int) -> Optional[asyncio.Task]:
    """Return the asyncio task of the active execution for this chat, if any."""
    return _active_chat_tasks.get(chat_id)


def _mark_running(chat_id: int) -> None:
    _interrupt_flags[chat_id] = False


def _mark_interrupted(chat_id: int) -> None:
    _interrupt_flags[chat_id] = True


def _clear_interrupt(chat_id: int) -> None:
    _interrupt_flags.pop(chat_id, None)


def _is_interrupted(chat_id: int) -> bool:
    return bool(_interrupt_flags.get(chat_id))


def _max_turns_for_chat(chat: Chat) -> int:
    # A turn cap exists only as a runaway-cost backstop for occasional bad
    # model behavior — it should be rare to hit, not a routine ceiling that
    # truncates legitimate multi-step work (a layout task can easily spend
    # 10-15 turns). 100 is a generous ceiling for both chat and flow work;
    # exhausting it is handled gracefully (see the for/else in the loop).
    return 100


def _tool_scope_for_chat(chat: Optional[Chat], enabled_stimpacks: list[str] | None = None) -> str:
    """Keep flow chats sandboxed, except for an explicitly invoked assembly skill."""
    flow_id = getattr(chat, "flow_id", None)
    if flow_id is not None and "video-assembly" in (enabled_stimpacks or []):
        return "agent"
    return "flow" if flow_id is not None else "agent"


def _track_skill_invoked(chat_id: int, skill_name: str) -> None:
    """Emit stimpack_invoked {chatHash, stimpackSource, stimpackName?}.

    The invoked unit is a skill; source/name classification runs on its owning
    pack. The name passes only for marketplace packs (catalog data, D17) — dev /
    user-authored skill names are user content and never egress.
    """
    try:
        from object_hash import salted_hash
        from telemetry import get_telemetry_client
        from .stimpacks import find_skill, telemetry_stimpack_source
        found = find_skill(skill_name)
        source = telemetry_stimpack_source(found[0] if found else None)
        props = {
            "chatHash": salted_hash(f"chat:{chat_id}"),
            "stimpackSource": source,
        }
        if source == "marketplace":
            props["stimpackName"] = skill_name
        get_telemetry_client().track("stimpack_invoked", props, category="chat")
    except Exception:
        pass


def _format_raw_error(e: BaseException) -> str:
    """Build the raw-error text shown behind the chat error 'Details' disclosure.

    Stitches together: `ClassName: str(e)` on the first line, then any upstream
    provider detail the exception carries (cloud-routed errors propagate
    `upstream_message` / `upstream_metadata` / `upstream_status` through
    QuotaExceededError and ContentFilteredError so users can troubleshoot
    without devmode). For everything else, `str(e)` alone — which for LLM
    HTTP failures already includes "HTTP <status> from <url>: <body>" from
    llm_http.py and is the most useful single string for BYOAI / LM Studio
    debugging.
    """
    parts: list[str] = [f"{type(e).__name__}: {e}"]
    upstream_status = getattr(e, "upstream_status", None)
    upstream_message = getattr(e, "upstream_message", None)
    upstream_metadata = getattr(e, "upstream_metadata", None)
    if upstream_status is not None:
        parts.append(f"\nUpstream status: {upstream_status}")
    if upstream_message:
        parts.append(f"\nUpstream message:\n{upstream_message}")
    if upstream_metadata:
        try:
            meta_str = json.dumps(upstream_metadata, indent=2, default=str)
        except Exception:
            meta_str = str(upstream_metadata)
        parts.append(f"\nUpstream metadata:\n{meta_str}")
    return "".join(parts)


def _looks_like_h3_prompt_request(request_message: str | None, content: str) -> bool:
    """Recognize a prompt-only answer that needs the bilingual H3 envelope.

    The H3 schema check keeps this conservative: ordinary video replies and
    tool receipts never get sent through a second translation call.
    """
    if not request_message or not content:
        return False
    has_context_ir = "integrated_multimodal_description:" in content
    has_ref2va_ir = all(
        field in content
        for field in ("subject_definitions:", "detailed_description:", "overall_soundscape:")
    )
    if not (has_context_ir or has_ref2va_ir):
        return False
    request = request_message.casefold()
    prompt_signal = re.search(
        r"\b(prompt|prompts|h3|traduction|translation|translate|chinois|chinese)\b|中文",
        request,
    )
    if not prompt_signal:
        return False
    media_signal = re.search(r"\b(video|vidéo|render|anime|lance|génère)\b", request)
    # “génère le prompt” is still a prompt request; a bare “génère la vidéo” is
    # not. Keep the explicit prompt/chinese wording authoritative.
    return not media_signal or bool(re.search(r"prompt|chinois|chinese|中文", request))


def _h3_translation_context(
    content: str,
    shot_contract: dict[str, Any] | None,
) -> tuple[str, float | None, list[dict[str, Any]]]:
    """Infer the translator's protocol context without changing the prompt."""
    contract = shot_contract if isinstance(shot_contract, dict) else {}
    manifest = list(contract.get("reference_manifest") or [])
    stripped = content.lstrip()
    if manifest or "subject_definitions:" in stripped:
        task = "ref2va"
    elif stripped.startswith("For the target video, at 0.00 seconds"):
        task = "i2va"
    elif stripped.startswith("How the reference pictures align"):
        task = "l2va" if "<Picture 1> (from [Shot" in stripped else "fl2va"
    else:
        task = "t2va"

    duration = contract.get("expected_duration")
    if duration is None:
        match = re.search(r"(?<![A-Za-z])(\d+(?:\.\d+)?)\s*-?second", content, re.IGNORECASE)
        duration = float(match.group(1)) if match else None
    try:
        duration = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None
    return task, duration, manifest


async def _ensure_h3_prompt_pair(
    content: str,
    *,
    request_message: str | None,
    project_id: int | None,
    shot_contract: dict[str, Any] | None,
) -> tuple[str, dict[str, Any] | None]:
    """Attach a validated Chinese production prompt to a prompt-only answer."""
    existing = parse_h3_prompt_pair(content)
    if existing:
        task, _, _ = _h3_translation_context(existing["english"], shot_contract)
        return content, prompt_pair_metadata(existing, h3_task=task)
    if not _looks_like_h3_prompt_request(request_message, content):
        return content, None

    from routes.prompt_enhancement import (
        TranslatePromptRequest,
        translate_prompt,
    )
    from prompt_pipeline import _h3_translation_is_structurally_preserved

    task, duration, manifest = _h3_translation_context(content, shot_contract)
    try:
        translated = (
            await translate_prompt(
                TranslatePromptRequest(
                    prompt=content,
                    target_language="Simplified Chinese",
                    h3_task=task,
                    h3_duration=duration,
                    h3_reference_manifest=manifest,
                    project_id=project_id,
                )
            )
        ).translated_prompt.strip()
    except Exception as exc:
        # The English prompt remains useful if the optional translation call is
        # temporarily unavailable. The next explicit prompt request can retry.
        log.warning("H3 bilingual prompt translation failed: %s", exc)
        return content, None

    if not translated or not re.search(r"[\u3400-\u9fff]", translated) or not _h3_translation_is_structurally_preserved(
        translated, content, task, manifest
    ):
        log.warning("H3 bilingual prompt translation failed language/structural validation")
        return content, None

    pair = {"english": content.strip(), "chinese": translated}
    return format_h3_prompt_pair(**pair), prompt_pair_metadata(pair, h3_task=task)


class _AgentInterrupted(Exception):
    """Internal signal that the current v2 run was interrupted by the user."""


def _raise_if_interrupted(chat_id: int) -> None:
    if _is_interrupted(chat_id):
        raise _AgentInterrupted()


async def _create_thinking_item(
    chat_id: int,
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> ChatItem:
    item = ChatItem(
        chat_id=chat_id,
        item_type="assistant_message",
        message_text="",
        item_metadata=json.dumps({"thinking_status": "in_progress"}),
    )
    session.add(item)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": item.to_dict(),
    })
    return item


async def _finalize_thinking_item(
    item: ChatItem,
    message_text: str,
    reasoning: str | None,
    duration_seconds: float,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    usage: Usage | None = None,
    model: str = "",
    elapsed_seconds: float = 0.0,
    tokens_per_second: float = 0.0,
    estimated_prompt_tokens: int = 0,
    shot_contract: dict[str, Any] | None = None,
    h3_prompt_pair: dict[str, Any] | None = None,
) -> None:
    item.message_text = message_text
    metadata = {
        "thinking_status": "completed",
        "thinking_content": reasoning or "",
        "thinking_duration_seconds": round(duration_seconds, 2),
    }
    if usage:
        metadata["llm_usage"] = {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "cache_read_input_tokens": usage.cache_read_input_tokens,
            "model": model,
            "elapsed_seconds": round(elapsed_seconds, 2),
            "tokens_per_second": round(tokens_per_second, 1),
            "estimated_prompt_tokens": int(estimated_prompt_tokens),
        }
    if isinstance(shot_contract, dict) and shot_contract.get("reference_manifest"):
        metadata["shot_contract_reference_manifest"] = shot_contract["reference_manifest"]
    if h3_prompt_pair:
        metadata["h3_prompt_pair"] = h3_prompt_pair
    item.item_metadata = json.dumps(metadata)
    await session.commit()
    await ws_manager.broadcast("chat_item_updated", {
        "chat_id": item.chat_id,
        "item": item.to_dict(),
    })


async def _fail_thinking_item(
    item: ChatItem,
    error_text: str,
    duration_seconds: float,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    usage: Usage | None = None,
    model: str = "",
    elapsed_seconds: float = 0.0,
    tokens_per_second: float = 0.0,
    estimated_prompt_tokens: int = 0,
) -> None:
    metadata = {
        "thinking_status": "failed",
        "thinking_content": error_text,
        "thinking_duration_seconds": round(duration_seconds, 2),
    }
    if usage:
        metadata["llm_usage"] = {
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "cache_read_input_tokens": usage.cache_read_input_tokens,
            "model": model,
            "elapsed_seconds": round(elapsed_seconds, 2),
            "tokens_per_second": round(tokens_per_second, 1),
            "estimated_prompt_tokens": int(estimated_prompt_tokens),
        }
    item.item_metadata = json.dumps(metadata)
    await session.commit()
    await ws_manager.broadcast("chat_item_updated", {
        "chat_id": item.chat_id,
        "item": item.to_dict(),
    })


async def _interrupt_in_progress_thinking_items(
    chat_id: int,
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> None:
    result = await session.execute(
        select(ChatItem)
        .where(ChatItem.chat_id == chat_id)
        .where(ChatItem.item_type == "assistant_message")
    )
    interrupted_items: list[ChatItem] = []
    for item in result.scalars().all():
        try:
            metadata = json.loads(item.item_metadata) if item.item_metadata else {}
        except (json.JSONDecodeError, TypeError):
            metadata = {}
        if metadata.get("thinking_status") != "in_progress":
            continue
        item.item_metadata = json.dumps({
            "thinking_status": "failed",
            "thinking_content": "Interrupted by user.",
            "thinking_duration_seconds": 0,
        })
        interrupted_items.append(item)

    if not interrupted_items:
        return

    await session.commit()
    for item in interrupted_items:
        await session.refresh(item)
        await ws_manager.broadcast("chat_item_updated", {
            "chat_id": chat_id,
            "item": item.to_dict(),
        })


def _enrich_tool_args(fn_name: str, fn_arguments: str) -> str:
    """Add display metadata (prefixed with _) to tool_args for frontend display."""
    try:
        args = json.loads(fn_arguments) if fn_arguments else {}
    except (json.JSONDecodeError, TypeError):
        return fn_arguments

    if fn_name == "skill" and args.get("name"):
        from .stimpacks import load_skill
        loaded = load_skill(args["name"])
        if loaded and loaded.skill.display_name:
            args["_display_name"] = loaded.skill.display_name

    if fn_name == "call_tool" and args.get("tool_id"):
        from .tools.discover import get_tool_display_name
        display = get_tool_display_name(args["tool_id"])
        if display:
            args["_display_name"] = display

    if fn_name == "run_code" and isinstance(args.get("label"), str):
        label = args["label"].strip()
        if label:
            args["_display_name"] = label

    if args.get("_display_name"):
        return json.dumps(args)
    return fn_arguments


def _parse_tool_args(raw_arguments: Optional[str]) -> dict:
    try:
        return json.loads(raw_arguments) if raw_arguments else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _is_generation_tool_call(fn_name: str, raw_arguments: Optional[str]) -> bool:
    """Return whether a tool call submits a generation via the SDK or CLI."""
    if fn_name == "run_code":
        code = _parse_tool_args(raw_arguments).get("code")
        return isinstance(code, str) and (
            "from stimma.tools." in code or "import stimma.tools." in code
        )
    if fn_name == "bash":
        cmd = _parse_tool_args(raw_arguments).get("command", "")
        return isinstance(cmd, str) and (
            "agy " in cmd or "codex exec" in cmd
        )
    if fn_name == "antigravity_image":
        return True
    return False


_is_generation_run_code = _is_generation_tool_call


def _generation_call_key(fn_name: str, raw_arguments: Optional[str]) -> str | None:
    """Return a stable key for an equivalent paid generation request."""
    if not _is_generation_tool_call(fn_name, raw_arguments):
        return None

    arguments = _parse_tool_args(raw_arguments)
    if fn_name == "antigravity_image":
        return f"{fn_name}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"
    value = arguments.get("code" if fn_name == "run_code" else "command")
    if not isinstance(value, str):
        return None
    return f"{fn_name}:{value.strip()}"


def _claim_generation_call(
    fn_name: str,
    raw_arguments: Optional[str],
    claimed_keys: set[str],
) -> str | None:
    """Claim a generation in the current tool batch or return a skip reason."""
    key = _generation_call_key(fn_name, raw_arguments)
    if key is None:
        return None
    if key not in claimed_keys:
        claimed_keys.add(key)
        return None
    return "Skipped duplicate generation request; the equivalent request is already running."


def _dump_tool_args(arguments: dict) -> str:
    return json.dumps(arguments)


def _provider_state_metadata(provider_state: dict | None) -> str | None:
    """Serialize opaque native-provider continuation state for a tool item."""
    return (
        json.dumps({"llm_provider_state": provider_state})
        if provider_state else None
    )


def _serialize_tool_result(fn_name: str, result_str: Any) -> str:
    if isinstance(result_str, (dict, list)):
        return json.dumps(result_str, default=str)
    if isinstance(result_str, str) and result_str.startswith("Error"):
        return json.dumps({
            "tool_name": fn_name,
            "error": result_str,
            "error_summary": result_str,
        })
    return str(result_str) if result_str is not None else ""


def _annotate_ask_sequence(
    current_args: dict,
    remaining_tool_calls: list[dict],
) -> tuple[dict, list[dict]]:
    """Add progress metadata when multiple ask_user calls occur back-to-back."""
    ask_sequence = [current_args]
    consecutive_count = 0

    for tc in remaining_tool_calls:
        if tc.get("fn_name") != "ask_user":
            break
        ask_sequence.append(_parse_tool_args(tc.get("fn_arguments")))
        consecutive_count += 1

    if len(ask_sequence) <= 1:
        return current_args, remaining_tool_calls

    question_plan = [
        str(args.get("question") or f"Question {idx}")
        for idx, args in enumerate(ask_sequence, start=1)
    ]
    total = len(ask_sequence)

    def annotate(args: dict, index: int) -> dict:
        enriched = dict(args)
        enriched.setdefault("question_index", index)
        enriched.setdefault("question_total", total)
        enriched.setdefault("question_plan", question_plan)
        return enriched

    updated_remaining = list(remaining_tool_calls)
    for offset in range(consecutive_count):
        updated = dict(updated_remaining[offset])
        updated["fn_arguments"] = _dump_tool_args(annotate(ask_sequence[offset + 1], offset + 2))
        updated_remaining[offset] = updated

    return annotate(current_args, 1), updated_remaining


async def _pause_for_ask_user(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    tool_call_id: str,
    turn: int,
    question_args: dict,
    remaining_tool_calls: Optional[list] = None,
) -> None:
    """Pause execution and create a HITL request for ask_user."""
    from ..hitl import HumanActionRequest

    question = question_args.get("question", "")
    ask_options = question_args.get("options")
    ask_questions = question_args.get("questions")

    gen_settings = {}
    await session.refresh(chat)
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass

    pending = {
        "tool_call_id": tool_call_id,
        "turn": turn,
        "remaining_tool_calls": remaining_tool_calls or [],
    }
    if question_args.get("video_review") is not None:
        from .video_plan import prepare_review, validate_assets
        await validate_assets(session, gen_settings.get("_video_plan") or {"assets": []})
        pending["video_review"], ask_options = prepare_review(gen_settings, question_args["video_review"])
        ask_questions = None
    gen_settings["_v2_ask_pending"] = pending
    chat.generation_settings = json.dumps(gen_settings)

    hitl_action = HumanActionRequest(
        type="ask_user",
        prompt=question,
        ask_options=ask_options,
        ask_questions=ask_questions,
        ask_question_index=question_args.get("question_index"),
        ask_question_total=question_args.get("question_total"),
        ask_question_plan=question_args.get("question_plan"),
        node_id=tool_call_id,
        tool_call_id=tool_call_id,
    )
    hitl_item = ChatItem(
        chat_id=chat.id,
        item_type="hitl_request",
        item_metadata=json.dumps(hitl_action.to_dict()),
    )
    session.add(hitl_item)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat.id,
        "item": hitl_item.to_dict(),
    })


async def _execute_tool_call(
    fn_name: str,
    fn_arguments: str,
    tool_call_id: str,
    chat_id: int,
    workspace_dir: str,
    project_workspace_dir: str | None,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    session_media_ids: list[int] | None = None,
    chat: Optional[Chat] = None,
    call_item_id: Optional[int] = None,
    shown_media_ids: set[int] | None = None,
    enabled_stimpacks: list[str] | None = None,
    parent_turn: int = 0,
    parent_remaining: list | None = None,
    effective_model_slug: str | None = None,
    needs_continuation_out: list[bool] | None = None,
    session_lock: Optional[asyncio.Lock] = None,
    skip_reason: str | None = None,
    run_context: dict[str, Any] | None = None,
) -> str:
    """Execute a single tool call and save the result ChatItem. Returns result string.

    ``needs_continuation_out``, if provided, is a mutable list the tool can
    append ``True`` to when its result represents unresolved work the agent
    must act on (not just narrate). The loop uses this to detect stalls.
    """
    _raise_if_interrupted(chat_id)
    tool_llm_usage = None
    unresolved_image = None
    injected_messages: list[dict] = []
    try:
        trace_arguments = json.loads(fn_arguments) if fn_arguments else {}
    except (json.JSONDecodeError, TypeError):
        trace_arguments = {"raw_arguments": fn_arguments or ""}
    trace_step_id = await start_agent_step(
        session,
        stage=trace_stage_for_tool(fn_name),
        name=fn_name,
        summary=trace_action_for_tool(fn_name, trace_arguments)["label"],
        detail={
            "tool": fn_name,
            "action": trace_action_for_tool(fn_name, trace_arguments),
            "arguments": redact_trace_value(trace_arguments),
        },
        tool_call_id=tool_call_id,
        ws_manager=ws_manager,
        session_lock=session_lock,
    )
    # Dispatch is scope-aware: a flow chat must never execute an agent-only
    # tool even if one somehow made it into the model's tool_calls (stale
    # schema from a prior turn, hallucination, etc.). Returns None → falls
    # through to the "unknown tool" error path below.
    chat_flow_id = getattr(chat, "flow_id", None) if chat else None
    chat_project_id = getattr(chat, "project_id", None) if chat else None
    scope = _tool_scope_for_chat(chat, enabled_stimpacks)
    tool = get_tool(fn_name, scope=scope)
    standalone_project_tool = (
        chat_project_id is None
        and fn_name in {
            "get_world_state",
            "get_project_direction",
            "list_shot_generations",
            "accept_shot_generation",
        }
    )
    raw_code = trace_arguments.get("code") if isinstance(trace_arguments, dict) else None
    requires_shot_contract = (
        fn_name == "run_code"
        and chat_project_id is not None
        and isinstance(raw_code, str)
        and any(token in raw_code.casefold() for token in ("minimax_h3", "reference_to_video", "image_to_video", "text_to_video", "generate_video_plan"))
        and not (run_context and isinstance(run_context.get("shot_contract"), dict))
    )
    if standalone_project_tool:
        result_str = (
            "Error: this standalone chat has no project World State or shot continuity context. "
            "Use the current-turn prompt and attached assets directly; no generation job was queued."
        )
    elif skip_reason:
        log.warning(
            "Chat %s: %s tool call %s",
            chat_id,
            skip_reason,
            tool_call_id,
        )
        result_str = skip_reason
    elif requires_shot_contract:
        result_str = (
            "Error: video generation preflight requires get_world_state with an explicit "
            "sequence_number, scene_number, and shot_number first. No generation job was queued."
        )
    elif tool:
        try:
            kwargs = json.loads(fn_arguments) if fn_arguments else {}
            kwargs["_tool_scope"] = scope
            kwargs["session_media_ids"] = session_media_ids if session_media_ids is not None else []
            if shown_media_ids is not None:
                kwargs["_shown_media_ids"] = shown_media_ids
            # Pass model slug to all tools that may call the LLM
            kwargs["_effective_model_slug"] = effective_model_slug
            # Pass parent item id, ws_manager, and loop context for delegate subagent
            if fn_name == "delegate" and call_item_id is not None:
                kwargs["_parent_item_id"] = call_item_id
                kwargs["_ws_manager"] = ws_manager
                kwargs["_parent_turn"] = parent_turn
                kwargs["_parent_remaining"] = parent_remaining or []
            # Pass enabled stimpacks so run_code can resolve stimpack lib modules
            if enabled_stimpacks:
                kwargs["_enabled_stimpacks"] = enabled_stimpacks
            # Mutable containers for tools to stash data back to us
            usage_out = {}
            kwargs["_llm_usage_out"] = usage_out
            kwargs["_injected_messages"] = injected_messages
            if needs_continuation_out is not None:
                kwargs["_needs_continuation_out"] = needs_continuation_out
            if run_context and isinstance(run_context.get("shot_contract"), dict):
                kwargs["_shot_contract"] = run_context["shot_contract"]

            if session_lock and fn_name != "bash":
                async with session_lock:
                    result_str = await tool.handler(
                        session=session,
                        chat_id=chat_id,
                        workspace_dir=workspace_dir,
                        project_workspace_dir=project_workspace_dir,
                        project_id=chat_project_id,
                        interrupt_checker=lambda: _is_interrupted(chat_id),
                        **kwargs,
                    )
            else:
                result_str = await tool.handler(
                    session=session,
                    chat_id=chat_id,
                    workspace_dir=workspace_dir,
                    project_workspace_dir=project_workspace_dir,
                    project_id=chat_project_id,
                    interrupt_checker=lambda: _is_interrupted(chat_id),
                    **kwargs,
                )
            # Pick up LLM usage from run_code (stashed on the mutable container)
            tool_llm_usage = usage_out.get("llm_usage")
            _raise_if_interrupted(chat_id)
        except (_AgentInterrupted, asyncio.CancelledError):
            await finish_agent_step(
                session,
                trace_step_id,
                status="cancelled",
                summary=f"{fn_name} interrupted",
                detail={"tool": fn_name, "status": "cancelled"},
                ws_manager=ws_manager,
                session_lock=session_lock,
            )
            raise
        except HumanActionRequired:
            await finish_agent_step(
                session,
                trace_step_id,
                status="paused",
                summary=f"{fn_name} paused for human approval",
                detail={"tool": fn_name, "status": "paused_for_human_action"},
                ws_manager=ws_manager,
                session_lock=session_lock,
            )
            raise
        except AntigravityImageUnresolved as exc:
            unresolved_image = exc
            result_str = f"Error: {exc}"
            if run_context is not None:
                run_context["unresolved_antigravity_image"] = exc
        except Exception as e:
            log.error(f"Tool {fn_name} error: {e}")
            result_str = f"Error: {e}"
    else:
        result_str = f"Error: Unknown tool '{fn_name}'"

    _raise_if_interrupted(chat_id)

    # Track media_ids produced by generation tools for lineage across tool calls
    if session_media_ids is not None and "<result media_id=" in result_str:
        match = re.search(r"<result media_id=(\d+)", result_str)
        if match:
            session_media_ids.append(int(match.group(1)))

    # World State is the source of the shot contract. Keep it in the current
    # agent run so a later run_code call cannot silently fall back to stale
    # scene references.
    if fn_name == "get_world_state" and run_context is not None:
        try:
            world_result = result_str if isinstance(result_str, dict) else json.loads(str(result_str or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            world_result = {}
        if isinstance(world_result, dict) and isinstance(world_result.get("generation_contract"), dict):
            run_context["shot_contract"] = world_result["generation_contract"]

    # Build tool_result metadata
    result_metadata_dict = {}
    if fn_name == "delegate" and call_item_id is not None:
        # Store subagent trace info for the debug modal
        try:
            delegate_args = json.loads(fn_arguments) if fn_arguments else {}
        except (json.JSONDecodeError, TypeError):
            delegate_args = {}
        result_metadata_dict["subagent_trace"] = {
            "task": delegate_args.get("task", ""),
            "specialist": delegate_args.get("specialist"),
            "context": delegate_args.get("context"),
            "parent_item_id": call_item_id,
        }
    if tool_llm_usage:
        result_metadata_dict["llm_usage"] = tool_llm_usage

    result_item = ChatItem(
        chat_id=chat_id,
        item_type="tool_result",
        tool_call_id=tool_call_id,
        tool_result=_serialize_tool_result(fn_name, result_str),
        item_metadata=json.dumps(result_metadata_dict) if result_metadata_dict else None,
    )
    if session_lock:
        async with session_lock:
            session.add(result_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": result_item.to_dict(),
            })
            if injected_messages:
                for inj in injected_messages:
                    inj_item = ChatItem(
                        chat_id=chat_id,
                        item_type="stimpack_injection",
                        message_text=inj["content"],
                        item_metadata=json.dumps({
                            "skill_name": inj.get("skill_name", ""),
                            "skill_display_name": inj.get("skill_display_name", ""),
                        }),
                    )
                    session.add(inj_item)
                    await session.commit()
                    await ws_manager.broadcast("chat_item_created", {
                        "chat_id": chat_id,
                        "item": inj_item.to_dict(),
                    })
    else:
        session.add(result_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": result_item.to_dict(),
        })
        if injected_messages:
            for inj in injected_messages:
                inj_item = ChatItem(
                    chat_id=chat_id,
                    item_type="stimpack_injection",
                    message_text=inj["content"],
                    item_metadata=json.dumps({
                        "skill_name": inj.get("skill_name", ""),
                        "skill_display_name": inj.get("skill_display_name", ""),
                    }),
                )
                session.add(inj_item)
                await session.commit()
                await ws_manager.broadcast("chat_item_created", {
                    "chat_id": chat_id,
                    "item": inj_item.to_dict(),
                })

    generation_job_id, trace_media_ids = trace_ids_from_value(result_str)
    trace_failed = (
        isinstance(result_str, str) and result_str.startswith("Error")
    ) or (
        isinstance(result_str, dict) and bool(result_str.get("error"))
    )
    await finish_agent_step(
        session,
        trace_step_id,
        status="failed" if trace_failed else "completed",
        summary=(
            f"{fn_name} failed"
            if trace_failed
            else f"{fn_name} completed"
        ),
        detail={
            "tool": fn_name,
            "action": trace_action_for_tool(fn_name, trace_arguments),
            "result": redact_trace_value(result_str),
            "result_summary": str(result_str or "")[:600],
            "llm_usage": redact_trace_value(tool_llm_usage) if tool_llm_usage else None,
        },
        generation_job_id=generation_job_id,
        media_ids=trace_media_ids,
        ws_manager=ws_manager,
        session_lock=session_lock,
    )

    # Broadcast run_code LLM usage so dev mode UI updates in real-time
    if tool_llm_usage and tool_llm_usage.get("calls", 0) > 0:
        tool_elapsed = tool_llm_usage.get("elapsed_seconds", 0.0)
        tool_comp = tool_llm_usage.get("completion_tokens", 0)
        await ws_manager.broadcast("llm_usage", {
            "chat_id": chat_id,
            "prompt_tokens": tool_llm_usage["prompt_tokens"],
            "completion_tokens": tool_comp,
            "total_tokens": tool_llm_usage["total_tokens"],
            "reasoning_tokens": tool_llm_usage["reasoning_tokens"],
            "tokens_per_second": round(tool_comp / tool_elapsed, 1) if tool_elapsed > 0 else 0,
            "cumulative_llm_seconds": round(tool_elapsed, 2),
            "source": "run_code",
        })

    if unresolved_image is not None and run_context is None:
        raise unresolved_image
    return result_str


def _build_tool_prompt(fn_name: str, kwargs: dict) -> str:
    """Build a human-readable permission prompt for a tool call."""
    if fn_name == "bash":
        purpose = str(kwargs.get("purpose", "")).strip()
        if purpose:
            return purpose
        cmd = kwargs.get("command", "")
        return f"Run {get_shell_runtime_name()} command: {cmd}"
    elif fn_name == "run_code":
        code = str(kwargs.get("code", "")).strip()
        preview = code.splitlines()[0][:80] if code else ""
        return f"Run Python code: {preview}" if preview else "Run Python code"
    elif fn_name == "browse_web":
        action = kwargs.get("action", "")
        if action == "fetch":
            url = kwargs.get("url", "")
            return f"Fetch URL: {url}"
        query = kwargs.get("query", "")
        suffix = " (images)" if action == "search_images" else ""
        return f"Search the web{suffix}: {query}"
    elif fn_name == "call_tool":
        tool_id = kwargs.get("tool_id", "")
        inputs = kwargs.get("inputs", {})
        prompt = str(inputs.get("prompt", ""))[:80]
        return f"Generate with {tool_id}: {prompt}" if prompt else f"Generate with {tool_id}"
    elif fn_name == "antigravity_image":
        prompt = str(kwargs.get("prompt", "")).strip()
        refs = kwargs.get("reference_media_ids") or []
        suffix = f" with {len(refs)} reference image(s)" if refs else ""
        return f"Generate/edit one image with Antigravity CLI (Nano Banana Pro){suffix}: {prompt[:120]}"
    return f"Use tool: {fn_name}"


async def _needs_permission(
    fn_name: str,
    fn_arguments: str,
    chat: Chat,
    session: AsyncSession,
) -> bool:
    """Check if a tool call needs permission — handles both V2 gating and STP tool gating."""
    # V2 tool-level gating (bash, browse_web, run_code)
    if not await check_permission_for_call(fn_name, fn_arguments, chat, session):
        return True

    # For call_tool, also check per-STP-tool-id permission
    if fn_name == "call_tool":
        try:
            args = json.loads(fn_arguments) if fn_arguments else {}
            stp_tool_id = args.get("tool_id", "")
            if stp_tool_id and not await check_stp_permission(stp_tool_id, chat, session):
                return True
        except (json.JSONDecodeError, TypeError):
            pass

    return False


async def _pause_for_permission(
    fn_name: str,
    fn_arguments: str,
    tool_call_id: str,
    remaining_tool_calls: list,
    turn: int,
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    llm_provider_state: dict | None = None,
    shot_contract: dict | None = None,
) -> None:
    """Pause execution and create a HITL request for tool permission."""
    from ..hitl import HumanActionRequest, HumanActionRequired

    chat_id = chat.id
    kwargs = json.loads(fn_arguments) if fn_arguments else {}
    kwargs["_v2_tool_name"] = fn_name

    # Add tool display name for frontend when calling an STP tool
    if fn_name == "call_tool":
        tool_id = kwargs.get("tool_id", "")
        if tool_id:
            try:
                from providers.registry import ProviderRegistry
                from .tools.call_tool import _resolve_effective_task_type
                registry = ProviderRegistry()
                pt = registry.get_tool(tool_id)
                if pt:
                    provider, descriptor = pt
                    inputs = kwargs.get("inputs", {}) or {}
                    task_type = _resolve_effective_task_type(descriptor, inputs) if isinstance(inputs, dict) else None
                    kwargs = {
                        **kwargs,
                        "_display_name": descriptor.name,
                        "_provider_name": provider.provider_name,
                        "_task_type": task_type,
                    }
            except Exception:
                pass

    # Build HITL action
    hitl_action = HumanActionRequest(
        type="v2_tool_permission",
        prompt=_build_tool_prompt(fn_name, kwargs),
        node_id=tool_call_id,
        tool_call_id=tool_call_id,
        v2_tool_args=kwargs,
    )

    # Save pending state so resume can continue the loop
    pending = {
        "tool_name": fn_name,
        "tool_call_id": tool_call_id,
        "fn_arguments": fn_arguments,
        "remaining_tool_calls": remaining_tool_calls,
        "turn": turn,
        "llm_provider_state": llm_provider_state,
        "shot_contract": shot_contract,
    }
    gen_settings = {}
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass
    gen_settings["_v2_pending"] = pending
    chat.generation_settings = json.dumps(gen_settings)

    # Save HITL request ChatItem
    hitl_item = ChatItem(
        chat_id=chat_id,
        item_type="hitl_request",
        item_metadata=json.dumps(hitl_action.to_dict()),
    )
    session.add(hitl_item)
    await session.commit()

    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": hitl_item.to_dict(),
    })

    raise HumanActionRequired(hitl_action)


# Characters that survive a round trip through the model badly enough to break
# the file open that follows. macOS screenshot names carry U+202F (narrow no-break
# space) before AM/PM, and a model retyping that name emits a plain space — so the
# path it writes does not exist and the run dies on FileNotFoundError. Normalizing
# at copy time means the name the agent is told is the name on disk.
_UNICODE_SPACES = (
    "\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u202f\u205f\u3000"
)
# Zero-width characters are invisible in the prompt and unreproducible by hand.
_ZERO_WIDTH = "\u200b\u200c\u200d\ufeff"


def _workspace_safe_filename(filename: str) -> str:
    """Fold exotic whitespace in a copied attachment's name down to ASCII."""
    cleaned = filename
    for ch in _UNICODE_SPACES:
        cleaned = cleaned.replace(ch, " ")
    for ch in _ZERO_WIDTH:
        cleaned = cleaned.replace(ch, "")
    return cleaned.strip() or filename


async def _copy_media_to_workspace(
    media_ids: List[int],
    chat_id: int,
    session: AsyncSession,
    project_id: int | None = None,
) -> List[Dict[str, Any]]:
    """Copy selected media files into the workspace.

    Returns list of dicts: [{"media_id": 123, "filename": "image.png",
    "generated_by": "provider:tool", "task_type": "image-to-image",
    "source_media_ids": [41]}, ...] — the provenance keys are present only
    when the item recorded them, and feed the attachment note so the agent
    starts from the real generating tool instead of guessing.
    """
    workspace = get_workspace_dir(chat_id, project_id)
    copied = []
    result = await session.execute(
        select(MediaItem).where(MediaItem.id.in_(media_ids))
    )
    # Clipboard/context media are user-curated inputs, not disposable chat
    # blobs. Promote them on first use so the same references remain available
    # to generation, library search, lineage and future chat turns even when
    # the frontend only supplied a Media id.
    from asset_association_service import asset_for_media

    asset_ids: dict[int, int] = {}
    for media_id in dict.fromkeys(media_ids):
        try:
            asset = await asset_for_media(
                session,
                media_id,
                promote=True,
                origin_type="chat_context",
            )
            if asset is not None:
                asset_ids[media_id] = asset.id
        except Exception as exc:
            # A stale/deleted clipboard reference must not prevent the rest of
            # the user's prompt from reaching the agent.
            log.warning("Could not promote chat context media %s to Asset: %s", media_id, exc)
    for item in result.scalars().all():
        file_path = item.file_path
        if file_path and os.path.exists(file_path):
            filename = _workspace_safe_filename(os.path.basename(file_path))
            dest = os.path.join(str(workspace), filename)
            try:
                source_path = Path(file_path)
                if source_path.is_dir():
                    if os.path.exists(dest):
                        shutil.rmtree(dest)
                    shutil.copytree(file_path, dest)
                else:
                    shutil.copy2(file_path, dest)
                entry: Dict[str, Any] = {
                    "media_id": item.id,
                    "filename": filename,
                    "path": dest,
                }
                file_format = (item.file_format or Path(filename).suffix.lstrip(".")).lower()
                if file_format in {"mp4", "mov", "avi", "mkv", "webm", "m4v", "mpg", "mpeg"}:
                    entry["media_type"] = "video"
                elif file_format in {"png", "jpg", "jpeg", "webp", "bmp"}:
                    entry["media_type"] = "image"
                elif file_format in {"mp3", "wav", "flac", "aac", "m4a", "ogg"}:
                    entry["media_type"] = "audio"
                entry["file_format"] = file_format
                if item.id in asset_ids:
                    entry["asset_id"] = asset_ids[item.id]
                gen = {}
                if item.generation_metadata:
                    try:
                        gen = json.loads(item.generation_metadata) or {}
                    except (ValueError, TypeError):
                        gen = {}
                tool_id = item.tool_id or gen.get("tool_id")
                if tool_id:
                    entry["generated_by"] = tool_id
                if gen.get("task_type"):
                    entry["task_type"] = gen["task_type"]
                source_ids = [
                    s["media_id"] for s in gen.get("source_inputs") or []
                    if isinstance(s, dict) and s.get("media_id")
                ]
                if source_ids:
                    entry["source_media_ids"] = source_ids
                copied.append(entry)
            except Exception as e:
                log.warning(f"Failed to copy media {item.id} to workspace: {e}")
    return copied


async def _stamp_workspace_files_on_message(
    chat_id: int,
    workspace_files: List[Dict[str, Any]],
    session: AsyncSession,
) -> None:
    """Update the most recent user_message's metadata with workspace file info."""
    result = await session.execute(
        select(ChatItem)
        .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "user_message")
        .order_by(ChatItem.created_at.desc())
        .limit(1)
    )
    item = result.scalar_one_or_none()
    if not item:
        return

    metadata = {}
    if item.item_metadata:
        try:
            metadata = json.loads(item.item_metadata) if isinstance(item.item_metadata, str) else item.item_metadata
        except (json.JSONDecodeError, TypeError):
            metadata = {}

    metadata["workspace_files"] = workspace_files
    item.item_metadata = json.dumps(metadata)
    await session.commit()


async def run_agent(
    chat: Chat,
    user_message: str,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    selected_media_ids: Optional[List[int]] = None,
    max_turns: Optional[int] = None,
    force_plan: bool = False,
    artifact_context: Optional[dict] = None,
) -> None:
    """Run the v2 agentic loop for a chat.

    Iteratively calls the LLM, executes tool calls, and continues until
    the model produces a text response or max_turns is reached.

    artifact_context: {asset_id, revision_id, revision_number} the user was
    viewing in the artifact stage when they sent this message, if any.
    """
    chat_id = chat.id
    if max_turns is None:
        max_turns = _max_turns_for_chat(chat)

    # Telemetry: one agent_turn_completed per run (user message -> outcome).
    # The loop fills the stats in (tool count, resolved LLM config, last
    # visible content for the shared refusal classifier).
    turn_started = time.monotonic()
    turn_stats: dict = {"tool_call_count": 0, "llm_config": None, "last_content": None}
    trace_run_id: Optional[str] = None
    trace_status = "completed"
    trace_error: Optional[str] = None

    def _track_agent_turn(status: str, error_type: Optional[str] = None) -> None:
        try:
            from object_hash import salted_hash
            from telemetry import get_telemetry_client
            from telemetry_props import llm_config_fields
            props = {
                "chatHash": salted_hash(f"chat:{chat_id}"),
                **llm_config_fields(turn_stats.get("llm_config")),
                "durationMs": int((time.monotonic() - turn_started) * 1000),
                "toolCallCount": turn_stats.get("tool_call_count", 0),
                "status": status,
                "agentContext": "flow" if chat.flow_id is not None else "main",
            }
            if error_type:
                props["errorType"] = error_type
            get_telemetry_client().track("agent_turn_completed", props, category="chat")
        except Exception:
            pass

    def _track_gate_encountered(gate: str) -> None:
        try:
            from telemetry import get_telemetry_client
            get_telemetry_client().track("gate_encountered", {
                "gate": gate,
                "surface": "agent",
            }, category="account")
        except Exception:
            pass

    def _track_agent_error(error_type: str) -> None:
        try:
            from object_hash import salted_hash
            from telemetry import get_telemetry_client
            get_telemetry_client().track("agent_error", {
                "errorType": error_type,
                "chatHash": salted_hash(f"chat:{chat_id}"),
                "agentContext": "flow" if chat.flow_id is not None else "main",
            }, category="chat")
        except Exception:
            pass

    # Guard against concurrent execution. Callers serialize on the active task
    # before invoking run_agent, so this should not trip in practice — but if
    # it does, the frontend has already marked the agent as running, so a
    # silent return would leave it waiting for an agent_stopped that never
    # comes. Broadcast one so the UI recovers.
    if chat_id in _active_chat_executions:
        log.warning(f"Chat {chat_id}: Agent already running, skipping")
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "already_running"})
        return
    _active_chat_executions.add(chat_id)
    _mark_running(chat_id)
    current_task = asyncio.current_task()
    if current_task:
        _active_chat_tasks[chat_id] = current_task

    trace_run_id = await start_agent_run(
        session,
        project_id=getattr(chat, "project_id", None),
        chat_id=chat_id,
        request_summary=user_message,
        ws_manager=ws_manager,
    )

    # Copy any user-selected media into the workspace so the agent can access them
    if selected_media_ids:
        copied = await _copy_media_to_workspace(selected_media_ids, chat_id, session, chat.project_id)
        if copied:
            await _stamp_workspace_files_on_message(chat_id, copied, session)

    # Broadcast agent started
    await ws_manager.broadcast("agent_started", {"chat_id": chat_id})

    try:
        await _run_agentic_loop(
            chat, session, ws_manager, max_turns, start_turn=0, turn_stats=turn_stats,
            artifact_context=artifact_context,
            trace_run_id=trace_run_id,
            request_message=user_message,
        )
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})

        # Refusal classification (shared classifier, all agent surfaces) —
        # only the categorical label egresses.
        from refusal_detection import is_refusal
        if is_refusal(turn_stats.get("last_content")):
            trace_status = "failed"
            trace_error = "Model refusal"
            _track_agent_turn("failed", error_type="refusal")
        else:
            _track_agent_turn("completed")

    except _PermissionPause:
        trace_status = "paused"
        # Agent paused for permission — frontend will show HITL prompt
        # Don't broadcast agent_stopped; the agent is waiting, not done
        _track_agent_turn("paused_for_permission")

    except (_AgentInterrupted, asyncio.CancelledError):
        trace_status = "cancelled"
        trace_error = "Agent interrupted"
        log.info(f"Chat {chat_id}: v2 agent interrupted")
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})
        _track_agent_turn("cancelled")

    except QuotaExceededError as e:
        trace_status = "failed"
        trace_error = str(e)
        log.warning(f"Chat {chat_id}: Stimma Cloud quota exceeded: {e}")
        metadata = {
            "error_type": "quota_exceeded",
            "error_summary": str(e),
            "session": e.session,
            "weekly": e.weekly,
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("quota_exceeded")
        _track_agent_turn("quota_exceeded")
        _track_gate_encountered("quota_exhausted")

    except ContentFilteredError as e:
        trace_status = "failed"
        trace_error = str(e)
        log.warning(f"Chat {chat_id}: Content filtered")
        metadata = {
            "error_type": "content_filtered",
            "error_summary": str(e),
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("content_filtered")
        _track_agent_turn("failed", error_type="content_filtered")

    except LLMInsufficientBalanceError as e:
        trace_status = "failed"
        trace_error = str(e)
        log.warning(f"Chat {chat_id}: Insufficient balance: {e}")
        metadata = {
            "error_type": e.code,
            "error_summary": str(e),
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("subscription_required")
        _track_agent_turn("failed", error_type="subscription_required")
        _track_gate_encountered("tier_required")

    except LLMNotConfiguredError as e:
        trace_status = "failed"
        trace_error = str(e)
        log.warning(f"Chat {chat_id}: No LLM configured: {e}")
        metadata = {
            "error_type": e.code,
            "error_summary": str(e),
            "raw_error": _format_raw_error(e),
        }
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        _track_agent_error("llm_not_configured")
        _track_agent_turn("failed", error_type="llm_not_configured")
        _track_gate_encountered("signin_required")

    except Exception as e:
        trace_status = "failed"
        trace_error = str(e)
        log.error(f"V2 agent error for chat {chat_id}: {type(e).__name__}: {str(e)[:500]}")
        provider_error = classify_provider_http_error(e)
        metadata = {"raw_error": _format_raw_error(e)}
        message = str(e)
        if provider_error:
            error_type, message = provider_error
            metadata.update({"error_type": error_type, "error_summary": message})
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=message,
            item_metadata=json.dumps(metadata),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

        from telemetry_props import classify_agent_error
        _error_type = classify_agent_error(e)
        _track_agent_error(_error_type)
        _track_agent_turn("failed", error_type=_error_type)

    finally:
        await finish_agent_run(
            session,
            trace_run_id,
            status=trace_status,
            summary=("Agent loop finished" if trace_status == "completed" else None),
            error=trace_error,
            ws_manager=ws_manager,
        )
        _active_chat_executions.discard(chat_id)
        _active_chat_tasks.pop(chat_id, None)
        _clear_interrupt(chat_id)


class _PermissionPause(Exception):
    """Internal signal that the loop paused for a permission prompt."""
    pass


async def _run_agentic_loop(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    max_turns: int,
    start_turn: int = 0,
    pending_tool_calls: Optional[list] = None,
    session_media_ids: Optional[list[int]] = None,
    turn_stats: Optional[dict] = None,
    artifact_context: Optional[dict] = None,
    trace_run_id: Optional[str] = None,
    run_context_seed: Optional[dict] = None,
    request_message: str | None = None,
) -> None:
    """Run the core loop inside a correlation scope.

    Each entry (fresh run or HITL resume) is one agent-loop execution: it
    mints a run id and stamps chat id + agent context so Stimma Cloud LLM
    requests made anywhere inside (main loop, run_code llm(), specialists)
    carry the mechanical X-Stimma-* correlation headers.
    """
    owns_trace_run = trace_run_id is None
    if trace_run_id is None:
        trace_run_id = await start_agent_run(
            session,
            project_id=chat.project_id,
            chat_id=chat.id,
            request_summary="Agent continuation",
            ws_manager=ws_manager,
        )
    agent_context = "flow" if chat.flow_id is not None else "main"
    trace_status = "completed"
    trace_error = None
    try:
        with llm_correlation_context(agent_context, chat_id=chat.id, run_id=trace_run_id), agent_trace_context(trace_run_id):
            await _run_agentic_loop_inner(
                chat, session, ws_manager, max_turns,
                start_turn=start_turn,
                turn_stats=turn_stats,
                pending_tool_calls=pending_tool_calls,
                session_media_ids=session_media_ids,
                artifact_context=artifact_context,
                run_context_seed=run_context_seed,
                request_message=request_message,
            )
    except _PermissionPause:
        trace_status = "paused"
        raise
    except (_AgentInterrupted, asyncio.CancelledError):
        trace_status = "cancelled"
        trace_error = "Agent interrupted"
        raise
    except Exception as exc:
        trace_status = "failed"
        trace_error = str(exc)
        raise
    finally:
        if owns_trace_run:
            await finish_agent_run(
                session,
                trace_run_id,
                status=trace_status,
                error=trace_error,
                summary="Agent continuation finished" if trace_status == "completed" else None,
                ws_manager=ws_manager,
            )


async def _run_agentic_loop_inner(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    max_turns: int,
    start_turn: int = 0,
    pending_tool_calls: Optional[list] = None,
    session_media_ids: Optional[list[int]] = None,
    turn_stats: Optional[dict] = None,
    artifact_context: Optional[dict] = None,
    run_context_seed: Optional[dict] = None,
    request_message: str | None = None,
) -> None:
    """Core agentic loop. Extracted so resume_after_hitl can re-enter.

    Args:
        pending_tool_calls: If resuming mid-turn, the remaining serialized
            tool calls to execute before calling the LLM again.
        session_media_ids: Mutable list accumulating media_ids produced by
            call_tool across tool calls, used for lineage tracking.
        turn_stats: Optional mutable dict the caller uses for the
            agent_turn_completed telemetry event (tool count, resolved LLM
            config, last visible content for refusal classification).
        artifact_context: {asset_id, revision_id, revision_number} the user
            was viewing when they sent this message, if any — surfaced to
            the model as a system reminder when it's not the current revision.
    """
    from ..hitl import HumanActionRequired

    chat_id = chat.id
    chat_flow_id = chat.flow_id
    chat_project_id = chat.project_id
    chat_generation_settings = chat.generation_settings
    chat_model_slug = chat.model_slug
    chat_reasoning_effort = chat.reasoning_effort

    if turn_stats is None:
        turn_stats = {}
    workspace_dir = get_workspace_dir(chat_id, chat_project_id)
    project_workspace_dir = get_project_workspace(chat_project_id)
    if session_media_ids is None:
        session_media_ids = []
    shown_media_ids: set[int] = set()
    run_context: dict[str, Any] = dict(run_context_seed or {})
    resolved_config = await resolve_agent_config(chat, session)

    # Resolve the effective model + effort for this chat (chat -> project -> profile)
    project_default_slug = None
    project_effort = None
    if chat_project_id:
        from database import Project
        from sqlalchemy import select as sa_select
        proj_result = await session.execute(
            sa_select(Project.chat_model_slug, Project.chat_effort)
            .where(Project.id == chat_project_id)
        )
        proj_row = proj_result.first()
        if proj_row:
            project_default_slug, project_effort = proj_row
    effective_model_slug = resolve_chat_model_slug(
        chat_model_slug, project_default_slug
    )
    effective_effort = resolve_chat_effort(chat_reasoning_effort, project_effort)

    # Build system prompt once — stimpacks and other volatile context are delivered
    # via system reminders (injected into the last user message per turn)
    from .stimpacks import list_skills
    from .system_reminders import (
        build_artifact_context_reminder,
        build_model_identity_reminder,
        build_skills_reminder,
        build_user_program_edit_reminder,
    )
    all_skills = list_skills()
    notepad_state = format_notepad_for_prompt(str(workspace_dir))
    # Flow chats get a specialized system prompt + the flow directory as
    # the workspace for program.py edits. Everything else (tools, LLM,
    # broadcast) is shared with the main agent loop.
    if chat_flow_id is not None:
        from .flow_prompt import build_available_models_section, get_flow_system_prompt
        from flow_runtime import get_flow_dir
        system_prompt = get_flow_system_prompt(
            additional_instructions=resolved_config.additional_instructions,
            global_memory=resolved_config.global_memory,
            project_memory=resolved_config.project_memory,
            available_models=await build_available_models_section(chat_project_id),
        )
        flow_dir = get_flow_dir(chat_flow_id)
        if flow_dir.exists():
            workspace_dir = str(flow_dir)
    else:
        system_prompt = get_system_prompt(
            additional_instructions=resolved_config.additional_instructions,
            global_memory=resolved_config.global_memory,
            project_memory=resolved_config.project_memory,
            notepad_state=notepad_state,
        )

    # Materialize the read-only .stimma/ tool catalog into the workspace so the
    # agent (and flow author) can browse tools with ls/grep/cat and call them
    # via `from stimma.tools.<task> import <tool>`. Single source of truth shared
    # with the run_code import namespace; idempotent + fingerprinted, so this is
    # a cheap no-op when the provider catalog hasn't changed.
    h3_available = False
    try:
        from .tool_fs import ensure_task_tools, materialize_tool_fs
        from providers.registry import ProviderRegistry
        registry = ProviderRegistry.get_instance()
        await ensure_task_tools(registry, "reference-to-video")
        h3_available = any(
            "minimax-h3" in str(full_id).casefold()
            or "minimax_h3" in str(full_id).casefold()
            for full_id, _provider, _descriptor in registry.list_all_tools()
        )
        materialize_tool_fs(registry, workspace_dir)
    except Exception as e:
        log.warning(f"Failed to materialize .stimma/ tool catalog: {e}")

    # Track invoked skills for run_code lib modules ("stimpack_name" is the
    # legacy metadata key from before skills were addressed flat)
    _invoked_skills: set[str] = set()
    _invoked_result = await session.execute(
        select(ChatItem.item_metadata)
        .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "stimpack_injection")
    )
    for (meta_str,) in _invoked_result:
        if meta_str:
            try:
                meta = json.loads(meta_str) if isinstance(meta_str, str) else meta_str
                invoked_name = meta.get("skill_name") or meta.get("stimpack_name")
                if invoked_name:
                    _invoked_skills.add(invoked_name)
            except (json.JSONDecodeError, TypeError):
                pass

    # Scope flow chats to the flow sandbox. An explicitly invoked
    # video-assembly skill opts this chat into the agent sandbox so it can use
    # run_code/stimma.ffmpeg for the requested media operation.
    if chat.flow_id is not None and "video-assembly" in _invoked_skills:
        # Flow authoring uses flow_dir for program.py, but attachments live in
        # the durable chat workspace. Assembly must run where those files are.
        workspace_dir = get_workspace_dir(chat_id, chat_project_id)
    tool_scope = _tool_scope_for_chat(chat, list(_invoked_skills))
    # World State and shot-continuity tools are meaningful only when this chat
    # is attached to a project. Hiding them here prevents a model from burning
    # a tool call on a guaranteed "not attached to a project" response before
    # dispatching a direct generation from the current-turn references.
    project_context_tools = {
        "get_world_state",
        "get_project_direction",
        "list_shot_generations",
        "accept_shot_generation",
    }
    excluded_tools = project_context_tools if chat_project_id is None else set()
    tools_schema = get_tools_schema(tool_scope, exclude_names=excluded_tools)
    tools_enabled = bool(tools_schema)

    # Cumulative token usage for this agent session
    cumulative_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "reasoning_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    cumulative_llm_seconds = 0.0

    # Turn-termination state. A response with no tool calls is the model's
    # native end of turn, and we accept it whenever the user actually got a
    # reply — even mid-task. Forcing a continuation after a completed answer
    # is worse than a premature stop: re-invoked with nothing left to do, the
    # model invents work (it hallucinates the user's next request and
    # self-adopts it). `finish` remains a valid explicit exit — a bare finish
    # after `show` lets the images speak for themselves — but a substantive
    # closing message doesn't need it.
    #
    # Incomplete asset preparation is also observable: a planned missing
    # asset was filled during this run, but preparation/review remains. Read-
    # only questions and newly drafted plans do not activate that signal.
    # These text-only shapes get a single nudge before
    # we give up so a non-compliant model can't spin against max_turns:
    #   - a tool flagged unresolved work (`needs_continuation`, e.g. the flow
    #     build is still broken): the model must keep going, not narrate.
    #   - an empty turn: no visible message and no tool call (reasoning models
    #     sometimes spend the whole turn in the think block).
    # `consecutive_textonly` counts back-to-back text-only responses; a tool
    # call resets it. The `needs_continuation` list persists across iterations
    # so turn N's tool result is still visible at turn N+1's check.
    pending_stall_nudge: str | None = None
    consecutive_textonly = 0
    needs_continuation: list[bool] = []
    # Whether the user has seen anything this run — a non-empty assistant
    # message or surfaced media. Lets us catch a turn that ends (via `finish`
    # or empty narration) having shown nothing, which reasoning models do when
    # they spend the whole turn in the think block. `empty_finish_nudged` keeps
    # that recovery one-shot so a model that insists on finishing empty can't
    # spin against max_turns.
    produced_visible_output = False
    empty_finish_nudged = False
    from .video_plan import asset_preparation_needs_continuation, read_settings
    previous_video_plan = read_settings(chat).get("_video_plan")
    video_preparation_in_progress = False
    generation_keys: set[str] = set()

    # If resuming with pending tool calls, execute them first
    if pending_tool_calls:
        pending_generation_keys: set[str] = set()
        for index, tc_data in enumerate(pending_tool_calls):
            _raise_if_interrupted(chat_id)
            fn_name = tc_data["fn_name"]
            fn_arguments = tc_data["fn_arguments"]
            tool_call_id = tc_data["tool_call_id"]

            # `finish` is control flow, never a real tool — if it was batched
            # behind a permission-gated call, skip it here rather than
            # persisting a bogus tool_call/result. The loop below re-invokes
            # the model, which will call `finish` again to end cleanly.
            if fn_name == "finish":
                continue

            # Permission check (the first one was already approved, but
            # remaining calls in the same batch might need prompting too)
            if await _needs_permission(fn_name, fn_arguments, chat, session):
                remaining = pending_tool_calls[pending_tool_calls.index(tc_data):]
                remaining = remaining[1:]  # exclude current one
                try:
                    await _pause_for_permission(
                        fn_name, fn_arguments, tool_call_id,
                        remaining, start_turn, chat, session, ws_manager,
                        llm_provider_state=tc_data.get("llm_provider_state"),
                        shot_contract=run_context.get("shot_contract"),
                    )
                except HumanActionRequired:
                    raise _PermissionPause()

            # Enrich tool_args with display metadata for the frontend
            enriched_args = _enrich_tool_args(fn_name, fn_arguments)

            # Save tool_call ChatItem (wasn't saved before pause)
            call_item = ChatItem(
                chat_id=chat_id,
                item_type="tool_call",
                tool_name=fn_name,
                tool_call_id=tool_call_id,
                tool_args=enriched_args,
                item_metadata=_provider_state_metadata(tc_data.get("llm_provider_state")),
            )
            session.add(call_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": call_item.to_dict(),
            })

            if fn_name == "ask_user":
                ask_args = _parse_tool_args(fn_arguments)
                ask_args, updated_remaining = _annotate_ask_sequence(
                    ask_args,
                    pending_tool_calls[index + 1:],
                )
                await _pause_for_ask_user(
                    chat=chat,
                    session=session,
                    ws_manager=ws_manager,
                    tool_call_id=tool_call_id,
                    turn=start_turn,
                    question_args=ask_args,
                    remaining_tool_calls=updated_remaining,
                )
                return

            _raise_if_interrupted(chat_id)
            turn_stats["tool_call_count"] = turn_stats.get("tool_call_count", 0) + 1
            skip_reason = _claim_generation_call(
                fn_name, fn_arguments, pending_generation_keys
            )
            generation_keys.update(pending_generation_keys)
            await _execute_tool_call(
                fn_name, fn_arguments, tool_call_id,
                chat_id, workspace_dir, str(project_workspace_dir) if project_workspace_dir else None, session, ws_manager,
                session_media_ids=session_media_ids,
                chat=chat,
                call_item_id=call_item.id,
                shown_media_ids=shown_media_ids,
                enabled_stimpacks=list(_invoked_skills) if _invoked_skills else None,
                effective_model_slug=effective_model_slug,
                skip_reason=skip_reason,
                run_context=run_context,
            )
            if failure := run_context.get("unresolved_antigravity_image"):
                raise failure
            # Track newly invoked skills
            if fn_name == "skill":
                try:
                    skill_args = json.loads(fn_arguments) if fn_arguments else {}
                    if skill_args.get("action") == "invoke" and skill_args.get("name"):
                        _invoked_skills.add(skill_args["name"])
                        _track_skill_invoked(chat_id, skill_args["name"])
                except (json.JSONDecodeError, TypeError):
                    pass

    for turn in range(start_turn, max_turns):
        _raise_if_interrupted(chat_id)
        # Build messages from chat history with system reminders
        system_reminders = []
        # Each skill declares which environments it's eligible for
        # (`environments:` frontmatter); the reminder only advertises skills
        # opted into this surface. Flow chats historically got none — skills
        # authored for chat polluted trivial flow builds — so flow eligibility
        # is strict opt-in per skill, and eligibility still isn't activation:
        # the invoke judgment stays with the agent.
        skills_environment = "flow" if chat_flow_id is not None else "chat"
        skills_reminder = build_skills_reminder(
            all_skills, _invoked_skills, environment=skills_environment
        )
        if skills_reminder:
            system_reminders.append(skills_reminder)
        model_reminder = build_model_identity_reminder(effective_model_slug)
        if model_reminder:
            system_reminders.append(model_reminder)
        if pending_stall_nudge:
            system_reminders.append(pending_stall_nudge)
            pending_stall_nudge = None
        if chat_flow_id is not None:
            program_edit_reminder = build_user_program_edit_reminder(chat_flow_id)
            if program_edit_reminder:
                system_reminders.append(program_edit_reminder)
        if artifact_context:
            artifact_reminder = await build_artifact_context_reminder(session, artifact_context)
            if artifact_reminder:
                system_reminders.append(artifact_reminder)
        if chat_project_id is None:
            system_reminders.append(
                "STANDALONE CHAT MODE: this chat is not attached to a project. "
                "Use the prompt and current-turn clipboard/context assets directly. "
                "Do not call project World State, Project Direction, or shot-continuity tools; "
                "for a direct single-clip request follow video dispatch settings; interactive storyboards use video preparation."
            )
        else:
            system_reminders.append(
                "PROJECT CHAT MODE: project World State is available for scene/shot continuity. "
                "Use it only when the request needs project-scoped scene or continuity data; "
                "current-turn attachments remain the authoritative references for a direct generation request."
            )

        # The quick-video and image-backend switches are chat-level preferences. Keep them in the
        # model-visible dispatch context so every tool choice can honor them,
        # including the Codex/AGY CLI planner paths.
        video_quick_mode = True
        image_backend = None
        video_steps = 8
        video_resolution = "720"
        video_duration = 5.0
        await session.refresh(chat)
        chat_generation_settings = chat.generation_settings
        gen_settings = {}
        if chat_generation_settings:
            try:
                gen_settings = json.loads(chat_generation_settings)
                video_quick_mode = gen_settings.get("video_quick_mode") is not False
                image_backend = gen_settings.get("image_backend")
                video_preferences = normalize_video_chat_settings(gen_settings)
                video_steps = video_preferences["steps"]
                video_resolution = video_preferences["resolution"]
                video_duration = video_preferences["duration"]
            except (json.JSONDecodeError, TypeError):
                pass
        if h3_available:
            video_quick_mode = True
        effective_video_steps = 8 if video_quick_mode else video_steps
        current_video_plan = gen_settings.get("_video_plan")
        video_preparation_in_progress = asset_preparation_needs_continuation(
            previous_video_plan, current_video_plan, continuing=video_preparation_in_progress,
        )
        previous_video_plan = current_video_plan
        if current_video_plan:
            assets = current_video_plan["assets"]
            ready = sum(asset["media_id"] is not None for asset in assets)
            system_reminders.append(
                f"SAVED VIDEO PLAN: {current_video_plan['target_duration']:g}s, "
                f"{ready}/{len(assets)} assets bound, {len(current_video_plan['clips'])} clips planned. "
                "When resuming preparation, load the exact state with await stimma.video_plan() "
                "and reuse bound media IDs."
            )
        if h3_available:
            system_reminders.append(
                "VIDEO DISPATCH MODE (authoritative for this chat): "
                + ("MiniMax H3 ⚡ fast (8 steps imposed — NEVER use vanilla H3); always use `minimax_h3_i2v_turbo` (from `stimma.tools.image_to_video`) for 1 image / first+last frame, `minimax_h3_r2v_turbo` (from `stimma.tools.reference_to_video`) for multi-references or semantic anchor references, or `minimax_h3_t2v_turbo` (from `stimma.tools.text_to_video`) for text."
                   if video_quick_mode else
                   f"MiniMax H3 standard (full sampling, {video_steps} steps); always use `minimax_h3_i2v` (from `stimma.tools.image_to_video`) for 1 image / first+last frame, `minimax_h3_r2v` (from `stimma.tools.reference_to_video`) for multi-references or semantic anchor references, or `minimax_h3_t2v` (from `stimma.tools.text_to_video`) for text.")
                + " For a direct single-clip request without a preparation plan, generate via `run_code`: browse `.stimma/tools/` for the exact function, import it from `stimma.tools.<category>`, and pass still-image references in `input_images` and video references in `input_videos` (never put an MP4/MOV in `input_images`). For Ref2V, keep the image order in `input_images` and the video order in `input_videos`; use R2V for 2+ references or semantic anchors, I2V for exactly one starting frame, and T2V for text-only requests. Then call `stimma.show(r, role=\"final\", title=\"<Title> · MiniMax H3\")`."
            )
        else:
            system_reminders.append(
                "VIDEO DISPATCH MODE: MiniMax H3 is not currently connected. Storyboard/asset preparation and video settings can continue. "
                "For video execution, do not invent an adapter import or claim a queued job; report provider availability so the user can reconnect H3."
            )
        system_reminders.append(
            "CHAT VIDEO REFERENCE ROUTING (authoritative): treat attached video as a hard reference when "
            "the user includes a `<Video N>` tag. Use audio as a hard reference when the user includes "
            "an `<Audio N>` tag or explicitly asks to condition the generated clips on that audio. "
            "For longer audio conditioning, split with `stimma.split_audio`, assign one segment per clip "
            "in `input_audios`, and write the corresponding clip-local `<Audio 1>` tag in the R2V prompt. "
            "For a soundtrack the user wants to hear unchanged, use the original audio in the final edit. "
            "If an explicit reference tag points to a missing reference, generation is blocked with a "
            "`generation_reference_mismatch` warning. Ask the user to confirm before retrying; "
            "only after an explicit yes may you retry with `confirm_reference_mismatch=True`."
        )
        if chat_project_id is not None:
            system_reminders.append(
                "SHOT CONTRACT GATE: if get_world_state returns generation_contract, it overrides these chat defaults for this shot. "
                "Use the exact ordered reference_manifest and expected_duration/expected_dimensions. User-mentioned @references that are absent from the manifest are out of scope and must not be added to the prompt or input_images. Do not launch a video job until the previous accepted last frame is present and the prompt Picture labels match the actual input_images."
            )
        active_contract = run_context.get("shot_contract") if isinstance(run_context, dict) else None
        if isinstance(active_contract, dict):
            manifest_ids = [
                int(item["media_id"])
                for item in active_contract.get("reference_manifest") or []
                if item.get("media_id")
            ]
            workflow = active_contract.get("workflow")
            if workflow == "compose_opening_keyframe_then_i2v":
                system_reminders.append(
                    "ACTIVE SHOT WORKFLOW (hard): this shot requires one composed opening keyframe followed by I2V. "
                    "RULES: "
                    "1. If the user asks for a prompt (e.g. 'Genère le prompt pour le plan N...'), return ONLY the complete Markdown prompt text without calling any image/video generation tools or announcing planning steps. "
                    f"2. Run `antigravity_image` once with the exact ordered reference manifest {manifest_ids} and output_role='intermediate'. "
                    "3. Then run I2V with exactly the returned keyframe media id; never pass the full manifest directly to I2V. "
                    "4. Do not retry or bypass a blocked workflow."
                )
            else:
                system_reminders.append(
                    "ACTIVE SHOT WORKFLOW: we already have the references and continuity last frame. "
                    "For direct video generation, call `minimax_h3_r2v` (or `minimax_h3_i2v`) with the resolved reference manifest in its exact order. "
                    "If the user asks for a prompt, return the formatted prompt text in Markdown without executing any generation tools."
                )
        system_reminders.append(
            f"VIDEO CHAT SETTINGS (authoritative override): requested resolution={video_resolution}, "
            f"duration={video_duration:g}s, effective steps={effective_video_steps}. "
            "Update these same visible controls during planning with await stimma.video_settings(duration=..., steps=..., resolution=..., fast=...). "
            "The dispatch layer applies the current controls to every H3 job. Duration is per clip (1–15s), not the final edit duration."
        )
        system_reminders.append(
            "VIDEO PREPARATION: for an interactive storyboard or multi-clip film, first persist all required assets (including missing placeholders), "
            "clip prompts and durations with await stimma.video_plan({...}); inside run_code, print(sdk_help('video_plan')) reads its exact schema. "
            "Generate the planned missing still assets one at a time, reuse the established references, and show each result as it becomes ready. "
            "Continue between assets without asking permission or approval for each image, unless the user explicitly requests those checkpoints. "
            "Continue in this same turn until the collective review: an announcement of the next image is followed by its tool call, not an end of turn. "
            "Once the asset set is ready, show it for one collective review with ask_user(video_review={media_ids: [all pending asset IDs]}). "
            "Once all assets and prompts are ready and reviewed, ask_user with video_review={start: true} for the explicit series launch. "
            "Then await stimma.generate_video_plan() runs the prepared clips one at a time and shows each result. "
            "Prepare everything before launch. The helper explicitly holds the Modal worker warm between multiple prepared clips and releases it on completion/error/interruption. "
            "Single generations retain the default fast shutdown; do not change global scaling settings or keep a GPU warm while waiting for asset reviews."
        )
        if gen_settings.get("_video_plan"):
            from .video_plan import preparation_errors
            prepared = gen_settings["_video_plan"]
            system_reminders.append(
                "ACTIVE VIDEO PREPARATION: " + json.dumps({
                    "target_duration": prepared["target_duration"],
                    "pending": preparation_errors(prepared),
                    "approved_media_ids": prepared["approved_media_ids"],
                    "completed_clips": list(prepared["outputs"]),
                }) + ". Read the complete plan with await stimma.video_plan(). Video dispatch is gated by its recorded reviews/start."
            )
        effective_image_backend = image_backend or "antigravity"

        if effective_image_backend == "both":
            system_reminders.append(
                "IMAGE DISPATCH MODE (authoritative for this chat): Routed via BOTH Antigravity (`agy`) and ChatGPT / Codex ImageGen (`codex`) in parallel. "
                "The local Stimma ComfyUI store and cloud balance are bypassed for still images. "
                "When requested to generate an image or scene, execute BOTH backends concurrently by emitting two `bash` tool calls in parallel within the same turn: "
                "1) Antigravity: `agy --dangerously-skip-permissions --add-dir \"$PWD\" --print-timeout 5m --print 'Generate <brief prompt>, save as <name>_antigravity.png' </dev/null >\"$PWD/.agy-last.log\" 2>&1`\n"
                "2) Codex: `codex exec --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check 'Generate <brief prompt>, save as <name>_codex.png' </dev/null >\"$PWD/.codex-last.log\" 2>&1`\n"
                "Both tool calls will execute simultaneously in parallel. Once both complete, show both resulting images using `show(path=\"<name>_antigravity.png\", title=\"<Title> · Antigravity\", role=\"final\")` and `show(path=\"<name>_codex.png\", title=\"<Title> · Codex ImageGen\", role=\"final\")`."
            )
        elif effective_image_backend == "codex_imagegen":
            system_reminders.append(
                "IMAGE DISPATCH MODE (authoritative for this chat): Routed via ChatGPT / Codex ImageGen (`codex`). "
                "The local Stimma ComfyUI store and cloud balance are bypassed for still images. "
                "To generate the first image, run via `bash` (timeout=600): "
                "codex exec --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check 'Generate <brief prompt>, save as <name>_codex.png' </dev/null >\"$PWD/.codex-last.log\" 2>&1. "
                "For follow-up edits or scene continuations in the same chat, use `codex exec resume --last` to reuse local session memory with only the prompt delta. "
                "Then immediately call `show(path=\"<name>_codex.png\", title=\"<Title> · Codex ImageGen\", role=\"final\")`."
            )
        else:
            system_reminders.append(
                "IMAGE DISPATCH MODE (authoritative for this chat): Routed via Antigravity (agy). "
                "The local Stimma ComfyUI store and cloud balance are bypassed for still images. "
                "For every still-image generation or edit, call the real `antigravity_image` tool. "
                "For a new image omit `reference_media_ids`; for an edit pass the exact ordered reference_media_ids and write the complete prompt with matching <Picture N> roles. "
                "The tool materializes references, invokes the real Antigravity CLI, ingests the output, and records lineage. "
                "Do not import local `stimma.tools.image_to_image` adapters and do not call the retired `call_tool` image route. "
                "Then call `show(media_id=<returned media_id>, role=\"final\")` (or role=\"intermediate\" for a candidate)."
            )

        # Resolve LLM config first so build_messages knows the window size and
        # we don't leave a dangling "thinking.." if no model is configured.
        llm_config = await get_chat_llm_config(
            effective_model_slug, role='agent', effort=effective_effort
        )
        turn_stats["llm_config"] = llm_config

        # The tools schema counts as prompt input at the provider but isn't in
        # the messages list — budget for it or small windows overflow.
        tools_overhead = len(json.dumps(tools_schema)) // 4 if tools_schema else 0
        messages, estimated_prompt_tokens = await build_messages(
            chat_id, session, system_prompt,
            system_reminders=system_reminders,
            max_context_tokens=llm_config.max_context_tokens,
            overhead_tokens=tools_overhead,
        )

        llm_trace_step_id = await start_agent_step(
            session,
            stage="llm",
            name="llm_completion",
            summary=f"Ask {llm_config.model or 'configured model'} for the next operational decision",
            detail={
                "turn": turn,
                "model": llm_config.model,
                "estimated_prompt_tokens": estimated_prompt_tokens,
                "tool_surface_enabled": bool(tools_schema),
            },
            ws_manager=ws_manager,
        )
        thinking_item = await _create_thinking_item(chat_id, session, ws_manager)
        llm_started_at = time.monotonic()

        tools = tools_schema if tools_enabled and tools_schema else None
        max_response_tokens = response_reserve(llm_config.max_context_tokens)

        try:
            resp = await llm_completion(
                llm_config, messages,
                tools=tools,
                cacheable=True,
                max_tokens=max_response_tokens,
                session_id=f"chat-{chat_id}",
                working_directory=str(workspace_dir),
                **agent_llm_options(enable_thinking=True),
            )
        except Exception as e:
            await finish_agent_step(
                session,
                llm_trace_step_id,
                status="failed",
                summary=f"LLM request failed: {type(e).__name__}",
                detail={"turn": turn, "error_type": type(e).__name__},
                ws_manager=ws_manager,
            )
            if tools_enabled and is_auto_tool_choice_unsupported_error(e):
                log.error(
                    f"Chat {chat_id}: vLLM rejected tool calling. "
                    f"Server needs --enable-auto-tool-choice --tool-call-parser <parser>. "
                    f"Falling back to text-only mode for this session."
                )
                tools_enabled = False
                continue
            await _fail_thinking_item(
                thinking_item,
                f"LLM error: {type(e).__name__}: {e}",
                time.monotonic() - llm_started_at,
                session,
                ws_manager,
            )
            raise

        content = resp.content
        active_contract = run_context.get("shot_contract") if isinstance(run_context, dict) else None
        prompt_pair_metadata_value = None
        if content:
            content, prompt_pair_metadata_value = await _ensure_h3_prompt_pair(
                content,
                request_message=request_message,
                project_id=chat_project_id,
                shot_contract=active_contract,
            )
        reasoning = resp.thinking
        if content and content.strip():
            produced_visible_output = True
            turn_stats["last_content"] = content

        # Accumulate token usage for this session
        cumulative_usage["prompt_tokens"] += resp.usage.prompt_tokens
        cumulative_usage["completion_tokens"] += resp.usage.completion_tokens
        cumulative_usage["total_tokens"] += resp.usage.total_tokens
        cumulative_usage["reasoning_tokens"] += resp.usage.reasoning_tokens
        cumulative_usage["cache_creation_input_tokens"] += resp.usage.cache_creation_input_tokens
        cumulative_usage["cache_read_input_tokens"] += resp.usage.cache_read_input_tokens
        cumulative_llm_seconds += resp.elapsed_seconds

        if reasoning:
            await _finalize_thinking_item(
                thinking_item,
                content,
                reasoning,
                time.monotonic() - llm_started_at,
                session,
                ws_manager,
                usage=Usage(**cumulative_usage),
                model=resp.model,
                elapsed_seconds=cumulative_llm_seconds,
                tokens_per_second=resp.tokens_per_second,
                estimated_prompt_tokens=estimated_prompt_tokens,
                shot_contract=active_contract,
                h3_prompt_pair=prompt_pair_metadata_value,
            )
        else:
            # No thinking content — remove the thinking item so no empty
            # "Thought for Xs" block appears in the UI.
            await session.delete(thinking_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_deleted", {
                "chat_id": chat_id,
                "item_id": thinking_item.id,
            })
            # If the LLM returned text content without reasoning, we still
            # need a message item for it.
            if content:
                # Store cumulative usage for the entire agent loop (not just this call),
                # so the session bar correctly totals all tokens across tool-call turns.
                usage_metadata = {
                    "llm_usage": {
                        "prompt_tokens": cumulative_usage["prompt_tokens"],
                        "completion_tokens": cumulative_usage["completion_tokens"],
                        "total_tokens": cumulative_usage["total_tokens"],
                        "reasoning_tokens": cumulative_usage["reasoning_tokens"],
                        "cache_creation_input_tokens": cumulative_usage["cache_creation_input_tokens"],
                        "cache_read_input_tokens": cumulative_usage["cache_read_input_tokens"],
                        "model": resp.model,
                        "elapsed_seconds": round(cumulative_llm_seconds, 2),
                        "tokens_per_second": round(resp.tokens_per_second, 1),
                        "estimated_prompt_tokens": int(estimated_prompt_tokens),
                    }
                }
                if isinstance(active_contract, dict) and active_contract.get("reference_manifest"):
                    usage_metadata["shot_contract_reference_manifest"] = active_contract["reference_manifest"]
                if prompt_pair_metadata_value:
                    usage_metadata["h3_prompt_pair"] = prompt_pair_metadata_value
                text_item = ChatItem(
                    chat_id=chat_id,
                    item_type="assistant_message",
                    message_text=content,
                    item_metadata=json.dumps(usage_metadata),
                )
                session.add(text_item)
                await session.commit()
                await ws_manager.broadcast("chat_item_created", {
                    "chat_id": chat_id,
                    "item": text_item.to_dict(),
                })

        # Broadcast cumulative usage for dev mode UI
        usage_broadcast = {
            "chat_id": chat_id,
            "prompt_tokens": cumulative_usage["prompt_tokens"],
            "completion_tokens": cumulative_usage["completion_tokens"],
            "total_tokens": cumulative_usage["total_tokens"],
            "reasoning_tokens": cumulative_usage["reasoning_tokens"],
            "cache_creation_input_tokens": cumulative_usage["cache_creation_input_tokens"],
            "cache_read_input_tokens": cumulative_usage["cache_read_input_tokens"],
            "context_tokens": resp.usage.prompt_tokens + resp.usage.cache_creation_input_tokens + resp.usage.cache_read_input_tokens,
            "model": resp.model,
            "tokens_per_second": round(resp.tokens_per_second, 1),  # this call
            "cumulative_llm_seconds": round(cumulative_llm_seconds, 2),
        }
        if resp.quota:
            usage_broadcast["quota"] = {
                "session_percent": resp.quota.session_percent,
                "weekly_percent": resp.quota.weekly_percent,
            }
        await ws_manager.broadcast("llm_usage", usage_broadcast)
        tool_calls = resp.tool_calls or None
        await finish_agent_step(
            session,
            llm_trace_step_id,
            status="completed",
            summary=(
                f"Model returned {len(tool_calls)} tool decision(s)"
                if tool_calls else
                "Model returned a user-facing response"
            ),
            detail={
                "turn": turn,
                "model": resp.model,
                "has_visible_response": bool(content and content.strip()),
                "tool_names": [call.name for call in (tool_calls or [])],
                "decision_summary": trace_decision_summary([call.name for call in (tool_calls or [])]),
                "usage": {
                    "prompt_tokens": resp.usage.prompt_tokens,
                    "completion_tokens": resp.usage.completion_tokens,
                    "reasoning_tokens": resp.usage.reasoning_tokens,
                    "elapsed_seconds": round(resp.elapsed_seconds, 3),
                },
            },
            ws_manager=ws_manager,
        )
        log.info(
            f"Chat {chat_id} turn {turn}: "
            f"reasoning={'yes (' + str(len(reasoning)) + ' chars)' if reasoning else 'none'}, "
            f"content_chars={len(content or '')}, "
            f"tool_calls={len(tool_calls) if tool_calls else 0}"
        )

        # Check for tool calls
        if tool_calls and tools_schema:
            # LLM is acting on its own — any stale continuation signal from
            # the prior turn is now superseded by the new tool batch. Clear
            # it so only the new batch's flags drive the stall check.
            needs_continuation.clear()
            finish_requested = False

            active_tool_calls = []
            seen_tool_call_ids: set[str] = set()
            claimed_generation_keys: set[str] = set()
            for i, tool_call in enumerate(tool_calls):
                _raise_if_interrupted(chat_id)
                fn_name = tool_call.name
                fn_arguments = tool_call.arguments
                tool_call_id = tool_call.id or f"call_{uuid.uuid4().hex[:12]}"

                # Some local transports can return the same structured tool
                # call twice. Persisting/executing it twice would submit a
                # paid generation twice, and duplicate IDs make the next
                # provider turn ambiguous.
                if tool_call_id in seen_tool_call_ids:
                    log.warning(
                        "Chat %s: ignoring duplicate tool call id %s",
                        chat_id,
                        tool_call_id,
                    )
                    continue
                seen_tool_call_ids.add(tool_call_id)

                # `finish` is the explicit end-of-turn signal — pure control
                # flow. Don't persist a tool_call item for it and don't execute it.
                if fn_name == "finish":
                    finish_requested = True
                    break

                # Showing one planned asset does not complete the whole set.
                # Keep blocking equivalent requests and unplanned follow-ups.
                generation_key = _generation_call_key(fn_name, fn_arguments)
                next_planned_asset = (
                    video_preparation_in_progress
                    and any(asset["media_id"] is None for asset in current_video_plan["assets"])
                    and generation_key not in generation_keys
                )
                if shown_media_ids and generation_key and not next_planned_asset:
                    log.warning(
                        "Chat %s: blocked duplicate generation tool call after final media %s",
                        chat_id,
                        sorted(shown_media_ids),
                    )
                    finish_requested = True
                    break

                if generation_key:
                    generation_keys.add(generation_key)
                active_tool_calls.append({
                    "fn_name": fn_name,
                    "fn_arguments": fn_arguments,
                    "tool_call_id": tool_call_id,
                    "skip_reason": _claim_generation_call(
                        fn_name, fn_arguments, claimed_generation_keys
                    ),
                })

            # Check if any tool in the batch needs permission or is ask_user
            has_pause_or_permission = False
            for tc_info in active_tool_calls:
                fname = tc_info["fn_name"]
                fargs = tc_info["fn_arguments"]
                if fname == "ask_user" or await _needs_permission(fname, fargs or "", chat, session):
                    has_pause_or_permission = True
                    break

            if has_pause_or_permission:
                for i, tc_info in enumerate(active_tool_calls):
                    _raise_if_interrupted(chat_id)
                    fn_name = tc_info["fn_name"]
                    fn_arguments = tc_info["fn_arguments"]
                    tool_call_id = tc_info["tool_call_id"]
                    skip_reason = tc_info.get("skip_reason")

                    remaining = []
                    for tc in active_tool_calls[i + 1:]:
                        remaining.append({
                            "fn_name": tc["fn_name"],
                            "fn_arguments": tc["fn_arguments"],
                            "tool_call_id": tc["tool_call_id"],
                            "llm_provider_state": resp.provider_state,
                        })

                    # Permission check before execution
                    if await _needs_permission(fn_name, fn_arguments or "", chat, session):
                        try:
                            await _pause_for_permission(
                                fn_name, fn_arguments, tool_call_id,
                                remaining, turn, chat, session, ws_manager,
                                llm_provider_state=resp.provider_state,
                                shot_contract=run_context.get("shot_contract"),
                            )
                        except HumanActionRequired:
                            raise _PermissionPause()

                    # Save tool_call ChatItem
                    call_item = ChatItem(
                        chat_id=chat_id,
                        item_type="tool_call",
                        tool_name=fn_name,
                        tool_call_id=tool_call_id,
                        tool_args=_enrich_tool_args(fn_name, fn_arguments),
                        item_metadata=_provider_state_metadata(resp.provider_state),
                    )
                    session.add(call_item)
                    await session.commit()
                    await ws_manager.broadcast("chat_item_created", {
                        "chat_id": chat_id,
                        "item": call_item.to_dict(),
                    })

                    # ask_user: pause with HITL prompt
                    if fn_name == "ask_user":
                        ask_args = _parse_tool_args(fn_arguments)
                        ask_args, updated_remaining = _annotate_ask_sequence(ask_args, remaining)
                        await _pause_for_ask_user(
                            chat=chat,
                            session=session,
                            ws_manager=ws_manager,
                            tool_call_id=tool_call_id,
                            turn=turn,
                            question_args=ask_args,
                            remaining_tool_calls=updated_remaining,
                        )
                        return

                    # Execute tool
                    _raise_if_interrupted(chat_id)
                    turn_stats["tool_call_count"] = turn_stats.get("tool_call_count", 0) + 1
                    try:
                        await _execute_tool_call(
                            fn_name, fn_arguments, tool_call_id,
                            chat_id, workspace_dir, str(project_workspace_dir) if project_workspace_dir else None, session, ws_manager,
                            session_media_ids=session_media_ids,
                            chat=chat,
                            call_item_id=call_item.id,
                            shown_media_ids=shown_media_ids,
                            enabled_stimpacks=list(_invoked_skills) if _invoked_skills else None,
                            parent_turn=turn,
                            parent_remaining=remaining,
                            effective_model_slug=effective_model_slug,
                            needs_continuation_out=needs_continuation,
                            skip_reason=skip_reason,
                            run_context=run_context,
                        )
                        if failure := run_context.get("unresolved_antigravity_image"):
                            raise failure
                    except HumanActionRequired:
                        # Delegate subagent paused for permission — propagate as _PermissionPause
                        raise _PermissionPause()

                    # Track newly invoked skills for run_code lib modules
                    if fn_name == "skill":
                        try:
                            skill_args = json.loads(fn_arguments) if fn_arguments else {}
                            if skill_args.get("action") == "invoke" and skill_args.get("name"):
                                _invoked_skills.add(skill_args["name"])
                                _track_skill_invoked(chat_id, skill_args["name"])
                        except (json.JSONDecodeError, TypeError):
                            pass
            else:
                # Parallel tool execution for all non-permission tools in batch
                created_call_items = []
                for tc_info in active_tool_calls:
                    fn_name = tc_info["fn_name"]
                    fn_arguments = tc_info["fn_arguments"]
                    tool_call_id = tc_info["tool_call_id"]
                    skip_reason = tc_info.get("skip_reason")
                    call_item = ChatItem(
                        chat_id=chat_id,
                        item_type="tool_call",
                        tool_name=fn_name,
                        tool_call_id=tool_call_id,
                        tool_args=_enrich_tool_args(fn_name, fn_arguments),
                        item_metadata=_provider_state_metadata(resp.provider_state),
                    )
                    session.add(call_item)
                    created_call_items.append(
                        (tool_call_id, fn_name, fn_arguments, call_item, skip_reason)
                    )

                if created_call_items:
                    await session.commit()
                    for _, _, _, call_item, _ in created_call_items:
                        await ws_manager.broadcast("chat_item_created", {
                            "chat_id": chat_id,
                            "item": call_item.to_dict(),
                        })

                    session_lock = asyncio.Lock()

                    async def _run_tool_coro(
                        tc_id: str,
                        fname: str,
                        fargs: str,
                        c_item: ChatItem,
                        skip_reason: str | None,
                    ):
                        _raise_if_interrupted(chat_id)
                        turn_stats["tool_call_count"] = turn_stats.get("tool_call_count", 0) + 1
                        try:
                            await _execute_tool_call(
                                fname, fargs, tc_id,
                                chat_id, workspace_dir, str(project_workspace_dir) if project_workspace_dir else None, session, ws_manager,
                                session_media_ids=session_media_ids,
                                chat=chat,
                                call_item_id=c_item.id,
                                shown_media_ids=shown_media_ids,
                                enabled_stimpacks=list(_invoked_skills) if _invoked_skills else None,
                                parent_turn=turn,
                                parent_remaining=[],
                                effective_model_slug=effective_model_slug,
                                needs_continuation_out=needs_continuation,
                                session_lock=session_lock,
                                skip_reason=skip_reason,
                                run_context=run_context,
                            )
                        except HumanActionRequired:
                            raise _PermissionPause()

                        if fname == "skill":
                            try:
                                skill_args = json.loads(fargs) if fargs else {}
                                if skill_args.get("action") == "invoke" and skill_args.get("name"):
                                    _invoked_skills.add(skill_args["name"])
                                    _track_skill_invoked(chat_id, skill_args["name"])
                            except (json.JSONDecodeError, TypeError):
                                pass

                    if len(created_call_items) == 1:
                        tc_id, fname, fargs, c_item, skip_reason = created_call_items[0]
                        await _run_tool_coro(tc_id, fname, fargs, c_item, skip_reason)
                    else:
                        tasks = [
                            _run_tool_coro(tc_id, fname, fargs, c_item, skip_reason)
                            for tc_id, fname, fargs, c_item, skip_reason in created_call_items
                        ]
                        await asyncio.gather(*tasks)

            if failure := run_context.get("unresolved_antigravity_image"):
                raise failure

            # The model invoked `finish` — explicit end of turn. `finish` is
            # pure control flow; the assistant's message is its closing remark.
            # But if the model finishes having surfaced nothing this run — no
            # message and no shown media — the turn produced zero visible
            # output (common when a reasoning model empties the whole turn into
            # the think block, e.g. greets in its reasoning then just finishes).
            # Nudge once for a real reply before accepting the finish; the empty
            # assistant item is dropped from history (conversation.py), so the
            # retry is a clean re-sample.
            if finish_requested:
                visible = produced_visible_output or bool(shown_media_ids)
                if not visible and not empty_finish_nudged:
                    empty_finish_nudged = True
                    pending_stall_nudge = (
                        "<system-reminder>\n"
                        "You called `finish` but haven't sent the user any message or shown any result, "
                        "so they would see nothing. Reply with a brief message now, then finish.\n"
                        "</system-reminder>"
                    )
                    continue
                break

            # A tool ran: the model is working, so any text-only streak is
            # cleared.
            consecutive_textonly = 0
            # Continue loop for next LLM call
            continue

        # Text response with no tool call — the model's native end of turn.
        # Accept it whenever the user got a visible reply and no tool has
        # flagged unresolved work. Incomplete preparation that progressed
        # during this run is also unresolved work. These cases get one
        # nudge before we give up, so the model can neither stall silently nor
        # spin:
        #   - unresolved work: a tool reported the job isn't done (e.g. the
        #     flow build is still broken) and the model narrated instead of
        #     fixing it.
        #   - empty turn: no visible message AND no tool call. Some reasoning
        #     models spend the whole turn inside the think block and emit no
        #     post-think content, so the user would see nothing. The empty
        #     assistant item is dropped from history (see conversation.py), so
        #     the retry is a clean re-sample, not a turn conditioned on silence.
        _raise_if_interrupted(chat_id)
        consecutive_textonly += 1
        empty_turn = not (content and content.strip())
        if (needs_continuation or empty_turn or video_preparation_in_progress) and consecutive_textonly < 2:
            if video_preparation_in_progress:
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    "A missing asset was just prepared and registered, but the active video plan still has unfinished preparation. "
                    "An announcement of the next generation is not completion. Continue with the next preparation tool call now; "
                    "when assets are ready, request their collective review with ask_user. Video launch still requires explicit approval. "
                    "If the user requested a checkpoint or only this one asset, use finish or ask_user to pause intentionally.\n"
                    "</system-reminder>"
                )
            elif needs_continuation:
                # Stronger signal: a tool reported unresolved work (e.g. the
                # flow build is still broken). Point the model straight at it.
                needs_continuation.clear()
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    "Your last tool call reported unresolved work (the flow build is still broken). "
                    "Continue with the tool call that fixes it — do not end on a narration-only message.\n"
                    "</system-reminder>"
                )
            else:
                pending_stall_nudge = (
                    "<system-reminder>\n"
                    "Your last turn produced no message and no tool call, so nothing was sent to the user. "
                    "Reply with a message now, or make the appropriate tool call if there is work to do.\n"
                    "</system-reminder>"
                )
            continue
        break
    else:
        # Every allowed turn ran without the model ending its own turn (no
        # `finish`, no text-only completion, no stall give-up — all of which
        # `break`). That's the runaway-cost backstop firing. Emit an honest
        # hand-off instead of stopping silently mid-task, which reads as the
        # agent giving up.
        log.warning(
            f"Chat {chat_id}: reached max_turns ({max_turns}) without finishing — emitting graceful hand-off"
        )
        limit_item = ChatItem(
            chat_id=chat_id,
            item_type="assistant_message",
            message_text=(
                f"I reached my step limit ({max_turns} actions) before wrapping this up, "
                "so I've paused here rather than run on indefinitely. Tell me to keep going "
                "and I'll pick up from where I left off."
            ),
            item_metadata=json.dumps({"max_turns_reached": True}),
        )
        session.add(limit_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": limit_item.to_dict(),
        })


async def _resume_delegate_after_permission(
    pending: dict,
    delegate_state: dict,
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
    workspace_dir: str,
) -> None:
    """Resume a delegate subagent after a tool permission was approved inside it."""
    from .tools.delegate import _run_delegate_loop

    chat_id = chat.id
    _raise_if_interrupted(chat_id)

    # Reconstruct the pending tool call for the delegate loop to execute
    resume_pending_tool = {
        "id": pending["tool_call_id"],
        "type": "function",
        "function": {
            "name": pending["tool_name"],
            "arguments": pending["fn_arguments"],
        },
    }

    # Resolve model slug for this chat
    _project_default = None
    if chat.project_id:
        from database import Project
        from sqlalchemy import select as sa_select
        _proj_r = await session.execute(
            sa_select(Project.chat_model_slug).where(Project.id == chat.project_id)
        )
        _project_default = _proj_r.scalar_one_or_none()
    from config import get_settings as _get_settings
    _eff_slug = resolve_chat_model_slug(
        chat.model_slug, _project_default
    )

    # Resume the delegate loop from saved state
    session_media_ids = delegate_state.get("session_media_ids", [])
    result, _usage = await _run_delegate_loop(
        task=delegate_state.get("task", ""),
        context=delegate_state.get("context"),
        specialist=delegate_state.get("specialist"),
        max_turns=delegate_state.get("max_turns", 20),
        session=session,
        chat_id=chat_id,
        workspace_dir=workspace_dir,
        project_workspace_dir=str(get_project_workspace(chat.project_id)) if chat.project_id else None,
        interrupt_checker=lambda: _is_interrupted(chat_id),
        session_media_ids=session_media_ids,
        parent_item_id=delegate_state.get("parent_item_id"),
        ws_manager=ws_manager,
        chat=chat,
        parent_turn=delegate_state.get("parent_turn", 0),
        parent_remaining=delegate_state.get("parent_remaining", []),
        effective_model_slug=_eff_slug,
        # Resume-specific params
        resume_messages=delegate_state.get("messages"),
        resume_from_turn=delegate_state.get("delegate_turn", 0),
        resume_pending_tool=resume_pending_tool,
        resume_remaining_tools=delegate_state.get("remaining_tools", []),
        resume_created_media_ids=delegate_state.get("created_media_ids", []),
    )

    # Save the delegate result as a tool_result ChatItem (the delegate call itself)
    parent_item_id = delegate_state.get("parent_item_id")
    if parent_item_id:
        result_item = ChatItem(
            chat_id=chat_id,
            item_type="tool_result",
            tool_call_id=f"delegate_{parent_item_id}",
            tool_result=result if isinstance(result, str) else str(result),
            parent_item_id=None,  # top-level result for the delegate call
        )
        session.add(result_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": result_item.to_dict(),
        })

    # Continue the parent agentic loop
    await _run_agentic_loop(
        chat, session, ws_manager,
        max_turns=_max_turns_for_chat(chat),
        start_turn=delegate_state.get("parent_turn", 0),
        pending_tool_calls=delegate_state.get("parent_remaining", []),
        session_media_ids=session_media_ids,
    )


async def resume_after_hitl(
    chat: Chat,
    response_data: Dict[str, Any],
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> None:
    """Resume v2 agent after a permission HITL response."""
    from ..hitl import parse_human_response, ToolPermissionResponse

    chat_id = chat.id
    await session.refresh(chat)

    # Parse the response
    response = parse_human_response("v2_tool_permission", response_data)
    if not isinstance(response, ToolPermissionResponse):
        log.error(f"Unexpected response type for v2_tool_permission: {type(response)}")
        return

    # Load pending state
    gen_settings = {}
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass

    pending = gen_settings.pop("_v2_pending", None)
    if not pending:
        log.warning(f"Chat {chat_id}: No _v2_pending state for resume")
        return

    # Save HITL response ChatItem
    response_item = ChatItem(
        chat_id=chat_id,
        item_type="hitl_response",
        item_metadata=json.dumps(response_data),
    )
    session.add(response_item)
    await session.commit()
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": response_item.to_dict(),
    })

    # Clear pending state
    chat.generation_settings = json.dumps(gen_settings)

    # Apply permission — for call_tool, use per-STP-tool-id gating
    scope = response.scope or "chat"
    if pending["tool_name"] == "call_tool":
        try:
            args = json.loads(pending["fn_arguments"]) if pending.get("fn_arguments") else {}
            stp_tool_id = args.get("tool_id", "")
        except (json.JSONDecodeError, TypeError):
            stp_tool_id = ""
        if stp_tool_id:
            await apply_stp_permission(stp_tool_id, scope, response.approved, chat)
        else:
            await apply_permission(pending["tool_name"], scope, response.approved, chat)
    else:
        await apply_permission(pending["tool_name"], scope, response.approved, chat)
    await session.commit()
    await session.refresh(chat)

    # Broadcast settings update so the permissions panel reflects the change
    if scope in ("chat", "always"):
        tool_config = {}
        if chat.agent_tool_config:
            try:
                tool_config = json.loads(chat.agent_tool_config)
            except json.JSONDecodeError:
                pass
        await ws_manager.broadcast("chat_agent_settings_updated", {
            "chat_id": chat_id,
            "settings": {
                "tool_config": tool_config,
            },
        })

    if not response.approved:
        # Denied — stop the agent and let the user decide what to do next
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})
        return

    # Approved — resume the agentic loop
    _active_chat_executions.add(chat_id)
    _mark_running(chat_id)
    current_task = asyncio.current_task()
    if current_task:
        _active_chat_tasks[chat_id] = current_task
    await ws_manager.broadcast("agent_started", {"chat_id": chat_id})

    try:
        _raise_if_interrupted(chat_id)
        workspace_dir = get_workspace_dir(chat_id, chat.project_id)
        project_workspace_dir = get_project_workspace(chat.project_id)

        # Resolve model slug for this chat
        _project_default_slug = None
        if chat.project_id:
            from database import Project
            from sqlalchemy import select as sa_select
            _proj_result = await session.execute(
                sa_select(Project.chat_model_slug).where(Project.id == chat.project_id)
            )
            _project_default_slug = _proj_result.scalar_one_or_none()
        from config import get_settings as _get_settings
        _effective_model_slug = resolve_chat_model_slug(
            chat.model_slug, _project_default_slug
        )

        delegate_state = pending.get("delegate_state")

        if delegate_state:
            # Resuming a delegate subagent — the tool needing permission was inside a delegate loop
            await _resume_delegate_after_permission(
                pending, delegate_state, chat, session, ws_manager, workspace_dir,
            )
        else:
            # Normal (non-delegate) resume
            tool_call_id = pending["tool_call_id"]

            # Save the tool_call item (wasn't saved before pause)
            call_item = ChatItem(
                chat_id=chat_id,
                item_type="tool_call",
                tool_name=pending["tool_name"],
                tool_call_id=tool_call_id,
                tool_args=_enrich_tool_args(pending["tool_name"], pending["fn_arguments"]),
                item_metadata=_provider_state_metadata(pending.get("llm_provider_state")),
            )
            session.add(call_item)
            await session.commit()
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": call_item.to_dict(),
            })

            _raise_if_interrupted(chat_id)
            # Preserve the paid opening keyframe across a permission resume.
            # The shot contract is persisted in the pending HITL state, while
            # the per-run media list is intentionally reconstructed here. The
            # exact keyframe must remain visible to the I2V preflight after a
            # second permission boundary.
            session_media_ids: list[int] = []
            resumed_keyframe_id = (pending.get("shot_contract") or {}).get(
                "opening_keyframe_media_id"
            )
            if resumed_keyframe_id:
                try:
                    session_media_ids.append(int(resumed_keyframe_id))
                except (TypeError, ValueError):
                    log.warning(
                        "Ignoring invalid resumed opening keyframe media id %r",
                        resumed_keyframe_id,
                    )
            shown_media_ids: set[int] = set()

            # Resolve invoked skills from conversation history for run_code lib
            # modules ("stimpack_name" is the legacy metadata key)
            _resume_result = await session.execute(
                select(ChatItem.item_metadata)
                .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "stimpack_injection")
            )
            enabled_stimpacks: list[str] = []
            for (meta_str,) in _resume_result:
                if meta_str:
                    try:
                        meta = json.loads(meta_str) if isinstance(meta_str, str) else meta_str
                        invoked_name = meta.get("skill_name") or meta.get("stimpack_name")
                        if invoked_name and invoked_name not in enabled_stimpacks:
                            enabled_stimpacks.append(invoked_name)
                    except (json.JSONDecodeError, TypeError):
                        pass

            await _execute_tool_call(
                pending["tool_name"], pending["fn_arguments"], tool_call_id,
                chat_id, workspace_dir, str(project_workspace_dir) if project_workspace_dir else None, session, ws_manager,
                session_media_ids=session_media_ids,
                chat=chat,
                call_item_id=call_item.id,
                shown_media_ids=shown_media_ids,
                enabled_stimpacks=enabled_stimpacks or None,
                effective_model_slug=_effective_model_slug,
                run_context={
                    "shot_contract": pending.get("shot_contract"),
                } if isinstance(pending.get("shot_contract"), dict) else {},
            )

            # Continue with remaining tool calls from the same batch, then loop
            await _run_agentic_loop(
                chat, session, ws_manager,
                max_turns=_max_turns_for_chat(chat),
                start_turn=pending.get("turn", 0),
                pending_tool_calls=pending.get("remaining_tool_calls"),
                session_media_ids=session_media_ids,
                run_context_seed={
                    "shot_contract": pending.get("shot_contract"),
                } if isinstance(pending.get("shot_contract"), dict) else None,
            )

        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})

    except _PermissionPause:
        # Paused again for another permission
        pass

    except (_AgentInterrupted, asyncio.CancelledError):
        log.info(f"Chat {chat_id}: v2 resume interrupted")
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})

    except Exception as e:
        log.error(f"V2 agent resume error for chat {chat_id}: {type(e).__name__}: {str(e)[:500]}")
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

    finally:
        _active_chat_executions.discard(chat_id)
        _active_chat_tasks.pop(chat_id, None)
        _clear_interrupt(chat_id)


async def resume_after_ask_user(
    chat: Chat,
    response_data: Dict[str, Any],
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> None:
    """Resume v2 agent after the user answers an ask_user prompt."""
    chat_id = chat.id
    await session.refresh(chat)

    # Handle case where frontend sends a plain string instead of a dict
    if isinstance(response_data, str):
        response_data = {"answer": response_data}
    answer = response_data.get("answer", "")

    # Load and clear pending state
    gen_settings = {}
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass

    pending = gen_settings.pop("_v2_ask_pending", None)
    if not pending:
        log.warning(f"Chat {chat_id}: No _v2_ask_pending state for resume")
        return

    from .video_plan import record_review
    record_review(gen_settings, pending, answer)

    # Save HITL response ChatItem
    response_item = ChatItem(
        chat_id=chat_id,
        item_type="hitl_response",
        item_metadata=json.dumps(response_data),
    )
    session.add(response_item)

    # Save tool_result ChatItem so the LLM sees the user's answer
    result_item = ChatItem(
        chat_id=chat_id,
        item_type="tool_result",
        tool_call_id=pending["tool_call_id"],
        tool_result=answer,
    )
    session.add(result_item)

    # Clear pending state
    chat.generation_settings = json.dumps(gen_settings)
    await session.commit()

    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": response_item.to_dict(),
    })
    await ws_manager.broadcast("chat_item_created", {
        "chat_id": chat_id,
        "item": result_item.to_dict(),
    })

    # Re-enter the agentic loop
    _active_chat_executions.add(chat_id)
    _mark_running(chat_id)
    current_task = asyncio.current_task()
    if current_task:
        _active_chat_tasks[chat_id] = current_task
    await ws_manager.broadcast("agent_started", {"chat_id": chat_id})

    try:
        await _run_agentic_loop(
            chat, session, ws_manager,
            max_turns=_max_turns_for_chat(chat),
            start_turn=pending.get("turn", 0) + 1,
            pending_tool_calls=pending.get("remaining_tool_calls"),
        )
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "completed"})

    except _PermissionPause:
        pass

    except (_AgentInterrupted, asyncio.CancelledError):
        log.info(f"Chat {chat_id}: v2 resume after ask_user interrupted")
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})

    except Exception as e:
        log.error(f"V2 agent resume_after_ask_user error for chat {chat_id}: {type(e).__name__}: {str(e)[:500]}")
        error_item = ChatItem(
            chat_id=chat_id,
            item_type="error",
            message_text=str(e),
        )
        session.add(error_item)
        await session.commit()
        await ws_manager.broadcast("chat_item_created", {
            "chat_id": chat_id,
            "item": error_item.to_dict(),
        })
        await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "error", "error": str(e)})

    finally:
        _active_chat_executions.discard(chat_id)
        _active_chat_tasks.pop(chat_id, None)
        _clear_interrupt(chat_id)


async def interrupt_execution(
    chat: Chat,
    session: AsyncSession,
    ws_manager: WebSocketManager,
) -> bool:
    """Interrupt an active v2 execution immediately."""
    chat_id = chat.id

    was_active = chat_id in _active_chat_executions
    _mark_interrupted(chat_id)
    _active_chat_executions.discard(chat_id)

    task = _active_chat_tasks.get(chat_id)
    if task and not task.done():
        task.cancel()

    await _interrupt_in_progress_thinking_items(chat_id, session, ws_manager)

    # Best-effort provider stop for in-flight STP operations/queues.
    try:
        from providers.registry import ProviderRegistry
        await ProviderRegistry.get_instance().interrupt_and_clear_all()
    except Exception as e:
        log.warning(f"Chat {chat_id}: failed provider interrupt on v2 cancel: {e}")

    # Clear any pending v2 HITL continuation state.
    # If there was a pending permission prompt, create a denial response so the
    # UI permanently shows it as resolved.
    await session.refresh(chat)
    gen_settings = {}
    created_hitl_responses: list[ChatItem] = []
    if chat.generation_settings:
        try:
            gen_settings = json.loads(chat.generation_settings)
        except json.JSONDecodeError:
            pass
    needs_commit = False
    if gen_settings.get("_video_plan", {}).get("authorized_key"):
        gen_settings["_video_plan"]["authorized_key"] = None
        needs_commit = True
    if "_v2_pending" in gen_settings:
        gen_settings.pop("_v2_pending", None)
        chat.generation_settings = json.dumps(gen_settings)

        # Save a hitl_response item so the prompt shows as denied on reload
        denial_item = ChatItem(
            chat_id=chat_id,
            item_type="hitl_response",
            item_metadata=json.dumps({"approved": False, "scope": "once"}),
        )
        session.add(denial_item)
        created_hitl_responses.append(denial_item)
        needs_commit = True

    if "_v2_ask_pending" in gen_settings:
        gen_settings.pop("_v2_ask_pending", None)
        chat.generation_settings = json.dumps(gen_settings)

        # Save a hitl_response so the ask_user prompt shows as interrupted
        dismiss_item = ChatItem(
            chat_id=chat_id,
            item_type="hitl_response",
            item_metadata=json.dumps({"answer": "", "interrupted": True}),
        )
        session.add(dismiss_item)
        created_hitl_responses.append(dismiss_item)
        needs_commit = True

    if needs_commit:
        chat.generation_settings = json.dumps(gen_settings)
        await session.commit()
        for item in created_hitl_responses:
            await session.refresh(item)
            await ws_manager.broadcast("chat_item_created", {
                "chat_id": chat_id,
                "item": item.to_dict(),
            })

    await ws_manager.broadcast("agent_stopped", {"chat_id": chat_id, "reason": "cancelled"})
    return was_active
