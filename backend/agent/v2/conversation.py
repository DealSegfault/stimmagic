"""V2 conversation builder — maps ChatItems to LLM messages."""

import base64
import json
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import ChatItem
from core.logging import get_logger
from .vision_payload import encode_agent_jpeg

log = get_logger(__name__)

# Context compression settings
STALE_TURN_THRESHOLD = 3       # Tool results older than this many user turns get compressed
TRUNCATION_MIN_CHARS = 500     # Only compress tool results larger than this
RECENT_TURNS_TO_KEEP = 5       # User turns to preserve in token-budget backstop
MAX_ACTIVE_VIEW_IMAGES = 4     # Hard multimodal budget; older images stay tool-retrievable
COMPACTION_PCT = 0.80          # Fraction of the context window we're willing to fill
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".mpg", ".mpeg"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg"}


def response_reserve(max_context_tokens: int) -> int:
    """Tokens held back from the prompt budget for the model's own output.

    Scales with the window (10%) and clamps to [2k, 8k]: small local windows
    (32k) still have room for history, and huge windows don't waste reserve
    on an output that rarely exceeds a few thousand tokens in agent usage.
    """
    return max(2_048, min(8_192, max_context_tokens // 10))


def compute_history_budget(max_context_tokens: int, system_tokens: int, overhead_tokens: int = 0) -> int:
    """Estimated-token budget for history + images after reserving system and response.

    overhead_tokens covers prompt content that isn't in the messages list —
    principally the tools schema (function definitions), which the provider
    counts as input. On 128k windows it's noise; on a 32k local model the
    agent's ~8k tool schema is a quarter of the window and ignoring it
    overflows the context.
    """
    return int(max_context_tokens * COMPACTION_PCT) - system_tokens - overhead_tokens - response_reserve(max_context_tokens)


async def build_messages(
    chat_id: int,
    session: AsyncSession,
    system_prompt: str,
    system_reminders: List[str] | None = None,
    max_context_tokens: int = 128_000,
    overhead_tokens: int = 0,
) -> tuple[List[Dict[str, Any]], int]:
    """Build LLM messages from chat history.

    Queries ChatItems ordered by created_at and maps them to OpenAI message format.
    Skips item types that don't map to conversation (generated_media, media_grid, etc.).
    Applies context compression to keep token usage within the window.

    Compression is persisted to the database so that the message prefix is stable
    across consecutive turns — this is critical for prompt caching (both Anthropic
    explicit cache_control and OpenAI automatic prefix caching).

    system_reminders: Optional list of runtime-injected reminder strings. These are
    appended to the last user message (like the timestamp) to provide per-turn
    system-authored context without modifying the cached system prompt prefix.
    Wrap each reminder in <system-reminder> tags before passing.

    max_context_tokens: Advertised window for the target model. Used to derive the
    compaction threshold (80% of window minus response reserve and system prompt).

    Returns (messages, estimated_prompt_tokens). The estimate is adjusted by a
    per-chat correction factor learned from prior turns' actual usage.
    """
    result = await session.execute(
        select(ChatItem)
        .where(ChatItem.chat_id == chat_id, ChatItem.parent_item_id.is_(None))
        .order_by(ChatItem.created_at.asc())
    )
    items = list(result.scalars().all())

    # Compress stale tool results and superseded run_code source directly in the
    # database. This ensures future rebuilds produce identical message prefixes.
    await _compress_stale_items(items, session)

    # Self-tuning: use prior turn's actual prompt_tokens vs. our estimate at the
    # time to correct the estimator for this chat. Charmodel/4 tends to
    # underestimate for Anthropic/Qwen and overestimate for some JSON-heavy cases.
    correction = _read_prior_correction(items)

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
    ]

    user_turn_indices = [i for i, item in enumerate(items) if item.item_type == "user_message"]
    cutoff_user_idx = (
        user_turn_indices[-STALE_TURN_THRESHOLD]
        if len(user_turn_indices) > STALE_TURN_THRESHOLD
        else 0
    )

    seen_provider_batches: set[str] = set()
    for i, item in enumerate(items):
        # A single assistant response can request several tools. ChatItems are
        # persisted call/result/call/result for execution/UI purposes, while
        # provider APIs require the original assistant batch exactly once.
        # Every call in a native-provider batch carries the same opaque state;
        # collapse duplicates here so replay is assistant(all calls), then all
        # tool results.
        if item.item_type == "tool_call" and item.item_metadata:
            try:
                metadata = json.loads(item.item_metadata) if isinstance(item.item_metadata, str) else item.item_metadata
                state = (metadata or {}).get("llm_provider_state")
                batch_key = json.dumps(state, sort_keys=True, separators=(",", ":")) if state else None
            except (json.JSONDecodeError, TypeError):
                batch_key = None
            if batch_key:
                if batch_key in seen_provider_batches:
                    continue
                seen_provider_batches.add(batch_key)
        include_images = (i >= cutoff_user_idx)
        msg = _item_to_message(item, include_images=include_images)
        if msg is not None:
            messages.append(msg)

    # Safety net: an interrupt or server restart can break the pairing between
    # tool calls and their results. Providers reject the whole conversation for
    # either half of that, bricking every later turn.
    _repair_tool_call_pairing(messages)

    # Token budget: drop middle messages if history exceeds budget.
    # Preserves first + last turns so the prefix stays anchored for caching.
    pre_tokens = _estimate_tokens(messages)
    budget = compute_history_budget(max_context_tokens, pre_tokens["system"], overhead_tokens)
    messages = _apply_token_budget(messages, budget=budget, correction=correction)
    # Trimming cuts on user-turn boundaries, so it should not split a call from
    # its result — but this is the last thing that touches the list before it
    # reaches the provider, and re-running it is cheap and idempotent.
    _repair_tool_call_pairing(messages)
    post_tokens = _estimate_tokens(messages)

    adjusted_total = int(post_tokens["total"] * correction)

    if pre_tokens["total"] != post_tokens["total"]:
        log.info(
            f"Chat {chat_id}: context compressed "
            f"{pre_tokens['total']}→{post_tokens['total']} est. tokens "
            f"(adj={adjusted_total}, budget={budget}, window={max_context_tokens}, "
            f"correction={correction:.2f})"
        )
    else:
        log.debug(
            f"Chat {chat_id}: context {post_tokens['total']} est. tokens "
            f"(adj={adjusted_total}, budget={budget}, window={max_context_tokens}, "
            f"correction={correction:.2f})"
        )

    # Inject timestamp and system reminders into the last user message
    # (not the system prompt) so they don't bust prompt cache.
    _inject_last_user_context(messages, system_reminders or [])

    return messages, adjusted_total


INTERRUPTED_TOOL_RESULT = (
    "[Tool execution was interrupted before completing. No result was recorded.]"
)


def _repair_tool_call_pairing(messages: List[Dict[str, Any]]) -> None:
    """Make every tool call/result pair well-formed. Mutates in place.

    Providers require each assistant tool call to be answered by a tool result
    in the immediately following run of messages — and reject a tool result
    that no such call issued. Both halves break in practice:

    * A turn killed after the tool_call item was persisted but before its
      result leaves a call with no answer.
    * A server restart can persist the result LATE, after the user has already
      sent another message. The result then sits far from its call, matching
      nothing that precedes it. Its own call, meanwhile, reads as unanswered.

    The second case is the nastier one: nothing is missing, so a synthesize-only
    pass sees a valid-looking history and the provider still 400s on the stray
    result. So drop first, then fill — in that order, or the late result would
    count as an answer and its call would be left bare.

    Both are permanent once persisted: the same malformed history is rebuilt on
    every subsequent turn, so the chat stays bricked until it is repaired here.
    """
    from llm import _normalize_parallel_tool_history

    messages[:] = _normalize_parallel_tool_history(messages)
    _drop_orphaned_tool_results(messages)
    _synthesize_missing_tool_results(messages)


def _drop_orphaned_tool_results(messages: List[Dict[str, Any]]) -> None:
    """Drop tool results that the preceding assistant message did not ask for."""
    kept: List[Dict[str, Any]] = []
    pending: set = set()
    for msg in messages:
        role = msg.get("role")
        if role == "tool":
            call_id = msg.get("tool_call_id")
            if call_id in pending:
                pending.discard(call_id)
                kept.append(msg)
            else:
                log.warning(
                    f"Dropping orphaned tool result (tool_call_id={call_id!r}) — "
                    "no immediately preceding assistant message issued it."
                )
            continue
        if role == "assistant" and msg.get("tool_calls"):
            pending = {c.get("id") or "" for c in msg["tool_calls"]}
        else:
            pending = set()
        kept.append(msg)
    messages[:] = kept


def _synthesize_missing_tool_results(messages: List[Dict[str, Any]]) -> None:
    """Insert synthetic tool results for assistant tool_calls with no result.

    Mutates messages in place. For each assistant message carrying tool_calls,
    the immediately following role=="tool" messages are matched by
    tool_call_id; any unmatched ids get a synthetic interrupted-result inserted
    after the real ones, preserving provider ordering requirements.
    """
    i = 0
    while i < len(messages):
        msg = messages[i]
        calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        if not calls:
            i += 1
            continue
        j = i + 1
        answered = set()
        while j < len(messages) and messages[j].get("role") == "tool":
            answered.add(messages[j].get("tool_call_id"))
            j += 1
        for call in calls:
            call_id = call.get("id") or ""
            if call_id in answered:
                continue
            messages.insert(j, {
                "role": "tool",
                "tool_call_id": call_id,
                "content": INTERRUPTED_TOOL_RESULT,
            })
            j += 1
        i = j


def _inject_last_user_context(
    messages: List[Dict[str, Any]],
    system_reminders: List[str],
) -> None:
    """Prepend timestamp and system reminders to the last user message (mutates in place).

    System reminders are runtime-injected, system-authored context that the model
    should treat as authoritative guidance. They're placed in the last user message
    (rather than the system prompt) to keep the prompt prefix stable for caching.
    """
    now = datetime.now().astimezone()
    timestamp = now.strftime("%Y-%m-%d %H:%M %Z")

    prefix_parts = [f"[Current date/time: {timestamp}]"]
    for reminder in system_reminders:
        prefix_parts.append(reminder)

    prefix = "\n".join(prefix_parts)

    for msg in reversed(messages):
        if msg.get("role") == "user" and msg.get("name") != "_stimma_context":
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = f"{prefix}\n\n{content}"
                return
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        part["text"] = f"{prefix}\n\n{part.get('text', '')}"
                        return
                content.insert(0, {"type": "text", "text": prefix})
                return


import re

_ELEMENT_HEADER_RE = re.compile(
    r">\s*-\s*(?P<type>location|character|prop)\s*·\s*\*\*(?P<name>.+?)\*\*\s*·\s*`@(?P<ref>[^`]+)`\s*\([^)]*?media_id:\s*(?P<media_id>\d+)",
    re.IGNORECASE,
)


def _extract_element_refs_from_text(text: str) -> List[Dict[str, Any]]:
    """Extract project elements with media_ids from formatted markdown headers."""
    refs = []
    for m in _ELEMENT_HEADER_RE.finditer(text):
        try:
            m_id = int(m.group("media_id"))
            refs.append({
                "filename": f"{m.group('name')}",
                "name": m.group("name"),
                "reference_id": m.group("ref"),
                "media_id": m_id,
                "element_type": m.group("type"),
            })
        except (ValueError, TypeError):
            continue
    return refs


def _workspace_file_note(f: Dict[str, Any]) -> str:
    """One attachment's note entry, with recorded provenance when present."""
    ref_tag = f" (@{f['reference_id']})" if f.get("reference_id") else ""
    note = f'{f.get("name") or f.get("filename") or "image"}{ref_tag} (media_id={f.get("media_id")}'
    if f.get("asset_id"):
        note += f', asset_id={f["asset_id"]}'
    if f.get("generated_by"):
        note += f', generated by {f["generated_by"]}'
    if f.get("task_type") and f.get("source_media_ids"):
        ids = ", ".join(str(i) for i in f["source_media_ids"])
        note += f', {f["task_type"]} of media {ids}'
    elif f.get("task_type"):
        note += f', {f["task_type"]}'
    return note + ")"


def _item_to_message(item: ChatItem, include_images: bool = True) -> Dict[str, Any] | None:
    """Convert a ChatItem to an LLM message dict, or None to skip."""
    if item.item_type == "user_message":
        text = item.message_text or ""
        metadata = None
        if item.item_metadata:
            try:
                metadata = json.loads(item.item_metadata) if isinstance(item.item_metadata, str) else item.item_metadata
            except (json.JSONDecodeError, TypeError):
                pass

        workspace_files = (metadata or {}).get("workspace_files") or []
        attachments = (metadata or {}).get("attachments") or []
        element_media_ids = (metadata or {}).get("element_media_ids") or []
        element_refs = _extract_element_refs_from_text(text)
        for em_id in element_media_ids:
            if isinstance(em_id, int) and not any(r.get("media_id") == em_id for r in element_refs):
                element_refs.append({"media_id": em_id})

        image_blocks = []
        image_notes = []
        video_notes = []
        audio_notes = []

        if workspace_files or attachments or element_refs:
            from .workspace import get_workspace_dir
            from .vision_payload import encode_agent_jpeg
            from PIL import Image

            try:
                ws_dir = get_workspace_dir(item.chat_id)
            except Exception:
                ws_dir = None

            all_refs = list(workspace_files)
            known_media_ids = {f.get("media_id") for f in all_refs if isinstance(f, dict) and f.get("media_id")}
            for att in attachments:
                if isinstance(att, dict) and att.get("media_id") and att["media_id"] not in known_media_ids:
                    all_refs.append(att)
                    known_media_ids.add(att["media_id"])
            for el in element_refs:
                if isinstance(el, dict) and el.get("media_id") and el["media_id"] not in known_media_ids:
                    all_refs.append(el)
                    known_media_ids.add(el["media_id"])

            img_index = 1
            for f in all_refs:
                if not isinstance(f, dict):
                    continue
                filename = f.get("filename") or f.get("name") or ""
                media_id = f.get("media_id")
                path_str = f.get("path")

                img_path = None
                if path_str and Path(path_str).exists():
                    img_path = Path(path_str)
                elif ws_dir and filename and (ws_dir / filename).exists():
                    img_path = ws_dir / filename
                elif media_id:
                    try:
                        from core.profile_context import get_current_profile
                        from app_dirs import get_profile_dir
                        prof_dir = get_profile_dir(get_current_profile())
                        media_dir = prof_dir / "objects" / "media" / str(media_id)
                        if media_dir.is_dir():
                            for child in media_dir.iterdir():
                                if child.is_file() and child.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
                                    img_path = child
                                    break
                    except Exception:
                        pass

                suffix = img_path.suffix.lower() if img_path else Path(filename).suffix.lower()
                declared_type = str(f.get("media_type") or "").lower()
                is_video = declared_type == "video" or suffix in VIDEO_EXTENSIONS
                is_image = declared_type == "image" or suffix in IMAGE_EXTENSIONS
                is_audio = declared_type == "audio" or suffix in AUDIO_EXTENSIONS
                note_str = _workspace_file_note(f) if (f.get("filename") or f.get("name")) and f.get("media_id") else (filename or str(media_id))
                if is_video:
                    # MiniMax H3 presents each reference video's soundtrack
                    # immediately before the matching video token in Ref2VA.
                    video_index = len(video_notes) + 1
                    video_notes.append(f"<Audio {video_index}> + <Video {video_index}>: {note_str}")
                elif is_image:
                    image_notes.append(f"<Picture {img_index}>: {note_str}")
                elif is_audio:
                    audio_index = len(audio_notes) + 1
                    audio_notes.append(f"<Audio {audio_index}>: {note_str}")
                else:
                    image_notes.append(note_str)

                if is_image and include_images and img_path and len(image_blocks) < MAX_ACTIVE_VIEW_IMAGES:
                    try:
                        from utils.image_ops import open_oriented
                        img = open_oriented(img_path)
                        w, h = img.size
                        max_side = 1024
                        if max(w, h) > max_side:
                            scale = max_side / max(w, h)
                            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
                        encoded = encode_agent_jpeg(img)
                        b64 = base64.b64encode(encoded).decode("ascii")
                        image_blocks.append({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{b64}",
                            },
                        })
                        img_index += 1
                    except Exception as e:
                        log.warning(f"Failed to encode user attachment {img_path}: {e}")
                elif is_image:
                    img_index += 1

        if image_notes:
            file_list = ", ".join(image_notes)
            text += f"\n\n[Attached reference images: {file_list}. Visual pixels are loaded in this message. Use <Picture N> only when the source prompt already contains that tag; otherwise keep the user prompt unchanged.]"

        if video_notes:
            file_list = ", ".join(video_notes)
            text += f"\n\n[Attached reference videos: {file_list}. These are whole-video references. Use them only if the source prompt already uses matching `<Video N>` tags. Do not add `<Video N>` or `<Audio N>` tags.]"

        if audio_notes:
            file_list = ", ".join(audio_notes)
            text += f"\n\n[Attached reference audio: {file_list}. Use only if the source prompt already contains matching `<Audio N>` tags. Do not add or invent tags.]"

        if image_blocks:
            return {"role": "user", "content": [{"type": "text", "text": text}] + image_blocks}

        return {"role": "user", "content": text}

    if item.item_type == "assistant_message":
        if not (item.message_text or "").strip():
            return None
        return {"role": "assistant", "content": item.message_text or ""}

    if item.item_type == "tool_call":
        # Reconstruct assistant message with tool_calls. Arguments must be
        # valid JSON on replay: strict providers (Fireworks, OpenAI) validate
        # historical tool_calls and 400 the WHOLE conversation on one
        # malformed entry, bricking every later turn. Wrap irreparable args
        # instead of replaying them raw.
        args = item.tool_args or "{}"
        try:
            json.loads(args)
        except (ValueError, TypeError):
            args = json.dumps({"_malformed_arguments": str(item.tool_args)[:2000]})
        tool_call = {
            "id": item.tool_call_id or "",
            "type": "function",
            "function": {
                "name": item.tool_name or "",
                "arguments": args,
            },
        }
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [tool_call],
        }
        if item.item_metadata:
            try:
                metadata = json.loads(item.item_metadata) if isinstance(item.item_metadata, str) else item.item_metadata
                state = (metadata or {}).get("llm_provider_state")
            except (json.JSONDecodeError, TypeError):
                state = None
            if isinstance(state, dict) and state.get("kind") == "anthropic_message":
                message["_stimma_provider_state"] = state
                state_calls = []
                for block in state.get("content") or []:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    state_calls.append({
                        "id": block.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": block.get("name", ""),
                            "arguments": json.dumps(block.get("input") or {}),
                        },
                    })
                if state_calls:
                    message["tool_calls"] = state_calls
            elif isinstance(state, dict) and state.get("kind") == "openai_chat_tool_batch":
                state_calls = state.get("tool_calls")
                if isinstance(state_calls, list) and state_calls:
                    message["tool_calls"] = state_calls
                message["_stimma_provider_state"] = state
        return message

    if item.item_type == "tool_result":
        content = item.tool_result or item.tool_error or ""
        if isinstance(content, str):
            # Check for __view_image__ marker — inject multimodal content
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict) and parsed.get("__view_image__"):
                    return _build_view_image_result(item.tool_call_id or "", parsed)
                content = json.dumps(parsed) if not isinstance(parsed, str) else parsed
            except (json.JSONDecodeError, TypeError):
                pass
        return {
            "role": "tool",
            "tool_call_id": item.tool_call_id or "",
            "content": str(content),
        }

    if item.item_type == "stimpack_injection":
        # Keep this user-shaped for provider prompt semantics, but mark it so
        # stateful transports do not mistake injected context for a new human
        # turn when locating an outstanding parallel tool-call batch.
        return {
            "role": "user",
            "name": "_stimma_context",
            "content": item.message_text or "",
        }

    # Skip: generated_media, media_grid, error, system, hitl_request, etc.
    return None


def _build_view_image_result(tool_call_id: str, marker: dict) -> dict:
    """Build a multimodal image/storyboard tool result, reading pixels from disk."""
    from PIL import Image

    file_path = marker.get("path", "")
    detail = marker.get("detail", "low")
    max_side = 1024 if detail == "high" else 512

    resolved = Path(file_path)
    if not resolved.exists():
        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": f"Image no longer available at {file_path} (workspace may have been cleaned up).",
        }

    try:
        from utils.image_ops import open_oriented
        img = open_oriented(resolved)
        w, h = img.size
        resized_for_payload = False
        # Markers written by current view_image point at a pre-rendered
        # snapshot and carry the source's native size. Older markers point at
        # the source file itself, so its pre-resize size IS the native size.
        native_w, native_h = marker.get("native_size") or (w, h)
        if max(w, h) > max_side:
            scale = max_side / max(w, h)
            w, h = int(w * scale), int(h * scale)
            img = img.resize((w, h), Image.LANCZOS)
            resized_for_payload = True

        # New markers already point at a cached JPEG snapshot. Read those bytes
        # directly so rebuilding a conversation does not repeat image encoding.
        if (
            marker.get("media_type") == "image/jpeg"
            and resolved.suffix.lower() in {".jpg", ".jpeg"}
            and not resized_for_payload
        ):
            encoded = resolved.read_bytes()
        else:
            # Legacy PNG markers are still accepted, but all model-bound bytes
            # use the same JPEG-85 policy as newly created snapshots.
            encoded = encode_agent_jpeg(img)
        b64 = base64.b64encode(encoded).decode("ascii")
    except Exception as e:
        log.warning(f"Failed to load image for view_image: {e}")
        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": f"Error loading image {file_path}: {e}",
        }

    if marker.get("view_kind") == "video_storyboard":
        video_info = marker.get("video_info") or {}
        duration = float(video_info.get("duration") or 0.0)
        fps = float(video_info.get("fps") or 0.0)
        source_name = Path(marker.get("source_path") or file_path).name
        frame_times = marker.get("frame_times") or []
        timestamps = ", ".join(f"{float(value):.2f}s" for value in frame_times)
        text = (
            f"Video storyboard loaded for {source_name}: {duration:.2f}s, {fps:.2f} fps, "
            f"{video_info.get('width') or '?'}x{video_info.get('height') or '?'}. "
            f"It contains {len(frame_times)} frames sampled at {timestamps}. "
            "Read tiles left-to-right, top-to-bottom and use their timestamp labels "
            "to ground the visual review. Audio was not analyzed."
        )
    elif (native_w, native_h) != (w, h):
        text = (
            f"Image loaded: native size {native_w}x{native_h}px, displayed downscaled "
            f"at {w}x{h}px. Express pixel coordinates in the native {native_w}x{native_h} "
            f"frame (estimate positions as fractions of the displayed image, then scale). "
            f"Analyze what you see."
        )
    else:
        text = f"Image loaded ({w}x{h}px). Analyze what you see."

    faces = marker.get("faces")
    if faces:
        face_parts = []
        for i, f in enumerate(faces, 1):
            face_parts.append(
                f"face {i}: x={f['x']:.3f} y={f['y']:.3f} w={f['width']:.3f} h={f['height']:.3f} (normalized 0-1, confidence={f['confidence']})"
            )
        text += f" Detected faces (normalized 0-1): {'; '.join(face_parts)}."

    layout_source = marker.get("layout_source")
    if layout_source:
        text += f" Layout HTML source copied to workspace: {layout_source}"

    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "content": [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ],
    }


# ---------------------------------------------------------------------------
# Context compression
# ---------------------------------------------------------------------------

def _estimate_tokens(messages: List[Dict[str, Any]]) -> Dict[str, int]:
    """Estimate token counts for a message list.

    Uses len/4 for text (rough but sufficient for logging/budgeting).
    Vision tokens are ~85 (low detail) or ~765 (high detail) per image.
    """
    system = 0
    history = 0
    images = 0

    for msg in messages:
        content = msg.get("content")
        role = msg.get("role", "")

        # Tool results are JSON/code-dense and tokenize nearer chars/3 than
        # the chars/4 of prose; underestimating them overflows small windows.
        divisor = 3 if role == "tool" else 4

        text_tokens = 0
        if isinstance(content, str):
            text_tokens = len(content) // divisor
        elif isinstance(content, list):
            # Multimodal content blocks
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        text_tokens += len(block.get("text", "")) // 4
                    elif block.get("type") == "image_url":
                        # Vision tokens vary by model family and detail level;
                        # Qwen-VL-style patch encoders run ~1300 tokens for a
                        # 1024px image. Underestimating here overflows small
                        # context windows, so budget high.
                        images += 900
        elif content is None:
            # Assistant message with tool_calls
            tool_calls = msg.get("tool_calls", [])
            for tc in tool_calls:
                fn = tc.get("function", {})
                text_tokens += len(fn.get("name", "")) // 4
                text_tokens += len(fn.get("arguments", "")) // 4

        if role == "system":
            system += text_tokens
        else:
            history += text_tokens

    return {"system": system, "history": history, "images": images, "total": system + history + images}


def _find_user_turn_boundaries(messages: List[Dict[str, Any]]) -> List[int]:
    """Return human turn boundaries, excluding injected skill instructions."""
    return [
        i for i, m in enumerate(messages)
        if m.get("role") == "user" and m.get("name") != "_stimma_context"
    ]


async def _compress_stale_items(
    items: List["ChatItem"],
    session: AsyncSession,
) -> None:
    """Compress stale tool results and superseded run_code source in the database.

    Modifies ChatItem rows in-place so that future build_messages() calls produce
    identical message prefixes — critical for prompt caching. Once a tool result
    is compressed, it stays compressed permanently.

    - Replaces large tool results older than STALE_TURN_THRESHOLD user turns
    - Replaces superseded run_code arguments with a line-count summary
    - Keeps at most MAX_ACTIVE_VIEW_IMAGES raw images, all from within the most
      recent STALE_TURN_THRESHOLD user turns. Older markers become lightweight
      placeholders and remain retrievable by calling view_image again.
    """
    # Find user turn boundaries in the items list
    user_turn_indices = [i for i, item in enumerate(items) if item.item_type == "user_message"]
    cutoff_idx = (
        user_turn_indices[-STALE_TURN_THRESHOLD]
        if len(user_turn_indices) > STALE_TURN_THRESHOLD
        else 0
    )

    view_image_indices: list[int] = []
    for i, item in enumerate(items):
        if item.item_type != "tool_result" or not item.tool_result:
            continue
        try:
            parsed = json.loads(item.tool_result)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(parsed, dict) and parsed.get("__view_image__"):
            view_image_indices.append(i)
    retained_image_indices = set(view_image_indices[-MAX_ACTIVE_VIEW_IMAGES:])

    # Build tool_call_id -> tool_name mapping and find the last run_code call
    call_id_to_name: Dict[str, str] = {}
    last_run_code_call_id: str | None = None
    for item in items:
        if item.item_type == "tool_call" and item.tool_call_id:
            call_id_to_name[item.tool_call_id] = item.tool_name or "tool"
            if item.tool_name == "run_code":
                last_run_code_call_id = item.tool_call_id

    dirty = False

    for i, item in enumerate(items):
        # Compress old tool results
        if item.item_type == "tool_result":
            content = item.tool_result or item.tool_error or ""
            if isinstance(content, str) and content:
                # view_image markers are a small JSON pointer (path/detail) in
                # the DB — the actual image bytes are read from disk and
                # re-embedded as base64 on every build_messages call, so they
                # never trip the TRUNCATION_MIN_CHARS length check below even
                # though they're the largest thing in the request. Age them
                # out by turn regardless of their (tiny) stored length.
                try:
                    parsed = json.loads(content)
                except (json.JSONDecodeError, TypeError):
                    parsed = None

                if (
                    isinstance(parsed, dict)
                    and parsed.get("__view_image__")
                    and (i < cutoff_idx or i not in retained_image_indices)
                ):
                    if item.tool_result:
                        if parsed.get("view_kind") == "video_storyboard":
                            item.tool_result = "[Video storyboard shown earlier in this conversation — call view_video again if you need to inspect it]"
                        else:
                            item.tool_result = "[Image shown earlier in this conversation — call view_image again if you need to see it]"
                        dirty = True
                    continue

            if i < cutoff_idx and isinstance(content, str) and len(content) > TRUNCATION_MIN_CHARS:
                tool_name = call_id_to_name.get(item.tool_call_id or "", "tool")
                placeholder = f"[{tool_name} result: {len(content)} chars — use the tool again if you need this data]"
                if item.tool_result and len(item.tool_result) > TRUNCATION_MIN_CHARS:
                    item.tool_result = placeholder
                    dirty = True
                elif item.tool_error and len(item.tool_error) > TRUNCATION_MIN_CHARS:
                    item.tool_error = placeholder
                    dirty = True

        # DeepSeek-Harness style Observation Rollup:
        # Compress stale bash image generation commands & outputs
        if i < cutoff_idx and item.item_type == "tool_call" and item.tool_name == "bash":
            args_str = item.tool_args or "{}"
            if "agy" in args_str or "codex" in args_str or "--dangerously" in args_str:
                try:
                    args = json.loads(args_str) if isinstance(args_str, str) else args_str
                    purpose = args.get("purpose", "generate image") if isinstance(args, dict) else "generate image"
                except Exception:
                    purpose = "generate image"
                item.tool_args = json.dumps({"command": "[CLI image generation]", "purpose": purpose})
                dirty = True

        if i < cutoff_idx and item.item_type == "tool_result":
            tool_name = call_id_to_name.get(item.tool_call_id or "", "tool")
            if tool_name == "bash" and (item.tool_result or item.tool_error):
                res = str(item.tool_result or item.tool_error or "")
                if len(res) > 30 or "exit code" in res or "agy" in res or "codex" in res:
                    item.tool_result = "[CLI generation step completed]"
                    item.tool_error = None
                    dirty = True

        # Compress stale read_file on .agy-last.log or .codex-last.log
        if i < cutoff_idx and item.item_type == "tool_call" and item.tool_name == "read_file":
            args_str = item.tool_args or "{}"
            if ".agy-last.log" in args_str or ".codex-last.log" in args_str:
                item.tool_args = json.dumps({"file_path": ".log"})
                dirty = True

        if i < cutoff_idx and item.item_type == "tool_result":
            tool_name = call_id_to_name.get(item.tool_call_id or "", "tool")
            if tool_name == "read_file" and item.tool_result and (".agy-last.log" in item.tool_result or ".codex-last.log" in item.tool_result or "Path: " in item.tool_result):
                item.tool_result = "[Log: image saved]"
                dirty = True

        # Prune stale tool errors older than cutoff
        if i < cutoff_idx and item.item_type == "tool_result" and item.tool_error:
            if not item.tool_error.startswith("[Resolved error:"):
                item.tool_error = f"[Resolved error: {item.tool_error[:80]}...]"
                dirty = True

        # Compress superseded run_code arguments
        if i < cutoff_idx and item.item_type == "tool_call" and item.tool_name == "run_code":
            if item.tool_call_id != last_run_code_call_id:
                args_str = item.tool_args or "{}"
                try:
                    args = json.loads(args_str)
                    code = args.get("code", "")
                    if code and not code.startswith("[Python"):
                        line_count = code.count("\n") + 1
                        args["code"] = f"[Python — {line_count} lines — superseded by later code]"
                        item.tool_args = json.dumps(args)
                        dirty = True
                except (json.JSONDecodeError, TypeError):
                    pass

    if dirty:
        await session.commit()


def _read_prior_correction(items: List["ChatItem"]) -> float:
    """Derive a tokens-per-estimated-token correction factor from the most
    recent assistant turn that recorded both the actual prompt_tokens and our
    estimate at call time.

    Returns 1.0 when no prior measurement is available (fresh chat or old
    items without estimated_prompt_tokens). Clamped to a reasonable band so
    one outlier can't wildly skew the budget.
    """
    for item in reversed(items):
        if item.item_type != "assistant_message":
            continue
        raw = item.item_metadata
        if not raw:
            continue
        try:
            meta = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            continue
        usage = (meta or {}).get("llm_usage")
        if not usage:
            continue
        actual = usage.get("prompt_tokens")
        estimated = usage.get("estimated_prompt_tokens")
        if not actual or not estimated:
            continue
        try:
            ratio = float(actual) / float(estimated)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        # Clamp so a single weird turn can't cut our budget in half or double it.
        return max(0.6, min(1.8, ratio))
    return 1.0


def _apply_token_budget(
    messages: List[Dict[str, Any]],
    *,
    budget: int,
    correction: float = 1.0,
) -> List[Dict[str, Any]]:
    """If estimated (corrected) history tokens exceed budget, drop middle messages.

    Preserves: system prompt, first user message + response, last RECENT_TURNS_TO_KEEP
    user turns with all their associated messages, and loaded skill instructions.
    Replaces the middle with a condensed placeholder.
    """
    tokens = _estimate_tokens(messages)
    effective = int((tokens["history"] + tokens["images"]) * correction)
    if effective <= budget:
        return messages

    user_turns = _find_user_turn_boundaries(messages)
    if len(user_turns) <= RECENT_TURNS_TO_KEEP + 1:
        return messages  # Not enough turns to meaningfully compress

    # Find the boundary between "keep start" and "keep end"
    # Keep: system (idx 0), first user msg + everything until second user msg
    first_user_idx = user_turns[0]
    second_user_idx = user_turns[1] if len(user_turns) > 1 else first_user_idx + 1

    # Keep: last RECENT_TURNS_TO_KEEP user turns and everything after them
    recent_cutoff_idx = user_turns[-RECENT_TURNS_TO_KEEP]

    if second_user_idx >= recent_cutoff_idx:
        return messages  # Start and end overlap, nothing to cut

    # Build the condensed message list
    start_section = messages[:second_user_idx]  # system + first user turn
    middle_section = messages[second_user_idx:recent_cutoff_idx]
    end_section = messages[recent_cutoff_idx:]

    middle_user_count = len(_find_user_turn_boundaries(middle_section))
    first_user_text = ""
    for m in messages:
        if m.get("role") == "user":
            first_user_text = (m.get("content") or "")[:200]
            break

    placeholder = {
        "role": "user",
        "content": (
            f"[{len(middle_section)} earlier messages covering {middle_user_count} turns "
            f"were condensed. The conversation began with: \"{first_user_text}\". "
            f"Use tools to re-fetch any data you need.]"
        ),
    }

    # Skills remain enabled until explicitly removed from the chat. Keep their
    # bodies too, so the invoke registry cannot outlive the model's instructions.
    skill_context = [m for m in middle_section if m.get("name") == "_stimma_context"]
    result = start_section + [placeholder] + skill_context + end_section

    log.info(
        f"Token budget applied: dropped {len(middle_section)} middle messages "
        f"({middle_user_count} turns), keeping first turn + last {RECENT_TURNS_TO_KEEP} turns"
    )

    return result


_STRICT_COMPACTION_PLACEHOLDER = {
    "role": "user",
    "content": "[Earlier turns were omitted to fit the model context window.]",
}


def _apply_token_budget_strict(
    messages: List[Dict[str, Any]],
    *,
    budget: int,
    correction: float = 1.0,
) -> List[Dict[str, Any]]:
    """Enforce a history budget by retaining complete, cache-friendly turns.

    The ordinary chat compactor intentionally keeps the first turn plus five
    recent turns, even when a very small window cannot hold all of them.  The
    ToolView mini-agent has a much larger fixed tool schema and can overflow a
    32k endpoint after only a few turns, so it needs a hard backstop.

    Keep the system prefix and, when it fits, the first turn.  Fill the tail
    with the newest contiguous complete turns.  A fixed placeholder separates
    them, so compaction never injects changing counts or summaries near the
    front of the request.  Live state is added to the final user message only
    after this function runs.
    """
    budget = max(0, int(budget))

    def _history_tokens(candidate: List[Dict[str, Any]]) -> int:
        tokens = _estimate_tokens(candidate)
        return int((tokens["history"] + tokens["images"]) * correction)

    if _history_tokens(messages) <= budget:
        return messages

    user_turns = _find_user_turn_boundaries(messages)
    if not user_turns:
        return messages

    prefix = messages[:user_turns[0]]
    turns = [
        messages[start:(user_turns[i + 1] if i + 1 < len(user_turns) else len(messages))]
        for i, start in enumerate(user_turns)
    ]
    if len(turns) == 1:
        # The current user message is authoritative and cannot be discarded.
        return prefix + turns[0]

    placeholder = [dict(_STRICT_COMPACTION_PLACEHOLDER)]
    first = turns[0]
    latest = turns[-1]

    keep_first = True
    result = prefix + first + placeholder + latest
    if _history_tokens(result) > budget:
        keep_first = False
        result = prefix + placeholder + latest
    if _history_tokens(result) > budget:
        # Even the fixed marker does not fit.  Keep only the current turn.
        return prefix + latest

    middle = turns[1:-1] if keep_first else turns[:-1]
    kept_recent: List[List[Dict[str, Any]]] = []
    for turn in reversed(middle):
        trial_recent = [turn] + kept_recent
        trial = prefix + (first if keep_first else []) + placeholder
        for kept_turn in trial_recent:
            trial += kept_turn
        trial += latest
        if _history_tokens(trial) > budget:
            break
        kept_recent = trial_recent
        result = trial

    omitted_turns = len(turns) - 1 - len(kept_recent) - (1 if keep_first else 0)
    log.info(
        f"Strict token budget applied: omitted {omitted_turns} turn(s), "
        f"kept_first={keep_first}, kept_recent={len(kept_recent) + 1}, "
        f"budget={budget}"
    )
    return result
