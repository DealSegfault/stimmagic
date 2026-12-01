"""Execute STP provider tools directly with media save."""

import asyncio
import json
import os
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from ..tools_registry import tool, ToolParameter

import app_dirs
from core.logging import get_logger
from core.profile_context import get_current_profile
from database import Chat, MediaItem, ProjectShot
from database import ChatItem
from providers.registry import ProviderRegistry
from generation_queue import get_generation_queue
from agent.jobs import wait_for_jobs
from agent.tools.stp_utils import (
    _resolve_lora_paths,
    _get_allowed_dimensions,
    _snap_to_allowed,
)
from ..video_settings import apply_video_chat_preferences, normalize_video_chat_settings, h3_timing
from shot_continuity_service import validate_generation_request

log = get_logger(__name__)

# Video backends can spend more than 30 minutes in a single ``processing``
# state without changing the database row. That is normal for a large H3
# Ref2VA render (the provider still emits transient progress events), so the
# generic wait_for_jobs stall threshold must be extended for video calls or
# the chat reports a false failure just before the file is finalized.
VIDEO_JOB_TYPES = frozenset({
    "image-to-video",
    "text-to-video",
    "reference-to-video",
    "video-to-video",
    "upscale-video",
    "video-stitch",
    "video-extend",
})
VIDEO_JOB_STALL_TIMEOUT_SECONDS = 3600.0


def _wait_timeout_for_task_type(task_type: str | None) -> float | None:
    """Return the stall timeout appropriate for the generation task."""
    return (
        VIDEO_JOB_STALL_TIMEOUT_SECONDS
        if str(task_type or "").casefold() in VIDEO_JOB_TYPES
        else None
    )

CONTROLNET_PREPROCESSORS = {"canny", "depth", "lineart", "lineart_realistic", "lineart_anime", "pose", "pose_hands"}
REFERENCE_VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".mpg", ".mpeg"}

# Keys the agent uses to request controlnet preprocessing inline
_CONTROLNET_TYPE_KEYS = {"x-controlnet", "controlnet", "controlnet_type",
                          "controlnet_preprocessor", "control_net"}
# Hallucinated keys that should be stripped silently (not errors, just noise)
_CONTROLNET_STRIP_KEYS = {"controlnet_strength", "cn_strength"}


def _json_safe_pathlikes(value: Any) -> Any:
    """Recursively normalize PathLike tool arguments before JSON transport.

    ``ToolResult.path`` is intentionally a ``Path``, and agent code commonly
    feeds it straight into a later media parameter. Once normalized, the media
    resolver treats it like an agent-written string path and imports it for
    durable lineage where appropriate.
    """
    if isinstance(value, os.PathLike):
        return os.fsdecode(os.fspath(value))
    if isinstance(value, dict):
        return {key: _json_safe_pathlikes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe_pathlikes(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_json_safe_pathlikes(item) for item in value)
    return value


def _coerce_dict_arg(value: Any) -> Any:
    """If ``value`` is a JSON-encoded dict, decode it; otherwise return unchanged.

    Some model/runtime combinations (notably vLLM tool-call templates and weaker
    models that double-encode JSON) deliver an object-valued arg as a quoted
    string like ``'{"k": 1}'`` instead of an actual dict. Caller still validates
    the type — this helper only un-strings, it doesn't coerce non-JSON.
    """
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return value
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return value


def _prompt_match_key(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


async def _select_h3_generation_prompt(
    prompt: Any,
    *,
    task_type: str,
    session: AsyncSession,
    chat_id: int | None,
) -> tuple[Any, dict[str, str] | None]:
    """Use the Chinese member of the latest bilingual H3 prompt pair.

    The agent may pass the whole envelope or copy only the English prompt from
    chat history. Both paths are resolved before a paid video job is queued.
    """
    if not isinstance(prompt, str) or "video" not in str(task_type).casefold():
        return prompt, None

    from h3_prompt_pair import parse_h3_prompt_pair, select_chinese_h3_prompt

    selected, pair = select_chinese_h3_prompt(prompt)
    if pair:
        return selected, pair
    if chat_id is None:
        return prompt, None

    try:
        result = await session.execute(
            select(ChatItem.item_metadata)
            .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "assistant_message")
            .order_by(ChatItem.created_at.desc())
            .limit(30)
        )
        for raw_metadata in result.scalars().all():
            metadata = raw_metadata
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (json.JSONDecodeError, TypeError):
                    continue
            if not isinstance(metadata, dict):
                continue
            stored_pair = parse_h3_prompt_pair(metadata.get("h3_prompt_pair"))
            if stored_pair and _prompt_match_key(prompt) == _prompt_match_key(stored_pair["english"]):
                return stored_pair["chinese"], stored_pair
    except Exception as exc:
        log.debug("Could not resolve bilingual H3 prompt from chat history: %s", exc)
    return prompt, None


def _extract_controlnet_config(
    params: Dict[str, Any],
) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Extract and remove controlnet config from the parameters dict.

    Returns (preprocessor_name, cn_params) or (None, None).
    """
    # Strip hallucinated keys silently
    for key in _CONTROLNET_STRIP_KEYS:
        params.pop(key, None)

    # Find the preprocessor name
    preprocessor = None
    for key in _CONTROLNET_TYPE_KEYS:
        if key in params:
            preprocessor = params.pop(key)

    if preprocessor is None:
        return None, None

    # Also extract optional controlnet_params
    cn_params = params.pop("controlnet_params", None)

    # Validate
    if preprocessor not in CONTROLNET_PREPROCESSORS:
        raise ValueError(
            f"Unknown controlnet preprocessor '{preprocessor}'. "
            f"Available: {', '.join(sorted(CONTROLNET_PREPROCESSORS))}"
        )

    return preprocessor, cn_params


def _resolve_effective_task_type(tool_descriptor, params: Dict[str, Any]) -> str:
    """Mirror ToolView task-type resolution for multi-task tools."""
    task_types = list(tool_descriptor.task_types or [])
    primary = tool_descriptor.task_type or (task_types[0] if task_types else "unknown")

    input_images = params.get("input_images", []) or []
    has_input_images = isinstance(input_images, list) and len(input_images) > 0
    input_videos = params.get("input_videos", []) or []
    has_input_videos = isinstance(input_videos, list) and len(input_videos) > 0

    if has_input_images and "image-to-image" in task_types:
        return "image-to-image"

    # Dual-mode video tools: text-to-video can become image-to-video when image input exists.
    if has_input_images and primary == "text-to-video" and "image-to-video" in task_types:
        return "image-to-video"

    if has_input_videos and "video-to-video" in task_types:
        return "video-to-video"

    return primary


def _r2v_variant_tool_id(tool_id: str) -> str | None:
    """Map an H3 I2V/T2V tool binding to its matching R2V binding."""
    if not re.search(r"minimax[_-]?h3", str(tool_id), re.IGNORECASE):
        return None
    if not re.search(r"(?:i2v|t2v)", str(tool_id), re.IGNORECASE):
        return None
    return re.sub(r"(?:i2v|t2v)", "r2v", str(tool_id), count=1, flags=re.IGNORECASE)


def _has_explicit_video_reference(prompt: Any) -> bool:
    return bool(re.search(r"<\s*Video\s+\d+\s*>", str(prompt or ""), re.IGNORECASE))


def _coerce_media_id(value: Any) -> Optional[int]:
    """Return a library media id from the scalar shapes used by tool calls."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
        match = re.match(r"^media[:_](\d+)$", stripped, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


def _value_path_suffix(value: Any) -> str:
    """Return a lower-case suffix for an on-disk/path-like media argument."""
    if isinstance(value, (str, os.PathLike)):
        raw = os.fsdecode(os.fspath(value)).strip()
        if re.match(r"^media[:_]\d+$", raw, flags=re.IGNORECASE):
            return ""
        return Path(raw).suffix.lower()
    return ""


async def _normalize_misclassified_video_inputs(
    params: Dict[str, Any],
    session: AsyncSession,
    workspace_dir: Optional[str],
) -> bool:
    """Move video references accidentally placed in ``input_images``.

    The chat agent historically received a reminder that said to pass every
    reference through ``input_images``.  For Ref2VA this is unsafe: ComfyUI
    then opens an MP4 with its image loader.  Normalize both path-based and
    library-id-based video values before schema resolution so the provider sees
    the typed ``input_videos`` field instead.
    """
    raw_images = params.get("input_images")
    if not isinstance(raw_images, list) or not raw_images:
        return False

    image_media_ids = params.get("input_media_ids")
    image_media_ids_list = image_media_ids if isinstance(image_media_ids, list) else None
    candidate_ids = {
        media_id
        for index, value in enumerate(raw_images)
        for media_id in (
            _coerce_media_id(value),
            _coerce_media_id(image_media_ids_list[index])
            if image_media_ids_list is not None and index < len(image_media_ids_list)
            else None,
        )
        if media_id is not None
    }

    media_by_id: dict[int, MediaItem] = {}
    if candidate_ids:
        # execute_call_tool can be reached concurrently through
        # asyncio.gather(). Never use the SDK's shared AsyncSession for this
        # lookup; SQLAlchemy rejects overlapping operations on that session.
        session_maker = None
        try:
            from database_registry import get_database_registry

            database = get_database_registry().get_database(get_current_profile())
            session_maker = getattr(database, "async_session_maker", None)
        except Exception as exc:
            log.debug("[call_tool_v2] Could not open profile DB for media typing: %s", exc)
        if session_maker is None and hasattr(session, "bind"):
            from sqlalchemy.ext.asyncio import async_sessionmaker

            session_maker = async_sessionmaker(session.bind, expire_on_commit=False)
        if session_maker is not None:
            try:
                async with session_maker() as lookup_session:
                    result = await lookup_session.execute(
                        select(MediaItem).where(MediaItem.id.in_(sorted(candidate_ids)))
                    )
                    media_by_id = {int(item.id): item for item in result.scalars().all()}
            except Exception as exc:
                log.debug("[call_tool_v2] Could not classify media ids as video: %s", exc)

    def is_video(value: Any, media: Optional[MediaItem]) -> bool:
        suffix = _value_path_suffix(value)
        if suffix in REFERENCE_VIDEO_EXTENSIONS:
            return True
        if media is None:
            return False
        formats = {
            str(getattr(media, "file_format", "") or "").lower().lstrip("."),
            Path(str(getattr(media, "file_path", "") or "")).suffix.lower().lstrip("."),
            Path(str(getattr(media, "original_filename", "") or "")).suffix.lower().lstrip("."),
        }
        return any(f".{fmt}" in REFERENCE_VIDEO_EXTENSIONS for fmt in formats if fmt)

    kept_images: list[Any] = []
    kept_image_media_ids: list[Any] = []
    moved: list[tuple[Any, Optional[int]]] = []
    for index, value in enumerate(raw_images):
        value_media_id = _coerce_media_id(value)
        paired_media_id = (
            _coerce_media_id(image_media_ids_list[index])
            if image_media_ids_list is not None and index < len(image_media_ids_list)
            else None
        )
        media = media_by_id.get(value_media_id or paired_media_id or -1)
        if is_video(value, media) or (paired_media_id is not None and is_video(paired_media_id, media)):
            # The generation queue accepts numeric ids in input_videos but not
            # the convenience ``media:<id>`` spelling supported by the image
            # resolver. Convert that spelling while preserving ordinary paths.
            video_value = (
                value_media_id
                if isinstance(value, str) and value.strip().lower().startswith(("media:", "media_"))
                else value
            )
            if isinstance(video_value, (str, os.PathLike)):
                video_path = Path(os.fsdecode(os.fspath(video_value))).expanduser()
                if not video_path.is_absolute() and workspace_dir:
                    video_path = Path(str(workspace_dir)) / video_path
                if video_path.is_file():
                    video_value = str(video_path.resolve())
            moved.append((video_value, value_media_id or paired_media_id))
            continue
        kept_images.append(value)
        if image_media_ids_list is not None and index < len(image_media_ids_list):
            kept_image_media_ids.append(image_media_ids_list[index])

    if not moved:
        return False

    params["input_images"] = kept_images
    if image_media_ids_list is not None:
        if kept_image_media_ids:
            params["input_media_ids"] = kept_image_media_ids
        else:
            params.pop("input_media_ids", None)
    elif not kept_images:
        # A few callers use a scalar input_media_ids value for a one-item
        # request. If that sole item was a video, it must not remain tagged as
        # an image lineage input after the move.
        params.pop("input_media_ids", None)

    current_videos = params.get("input_videos") or []
    if not isinstance(current_videos, list):
        current_videos = [current_videos]
    raw_video_ids = params.get("input_video_media_ids")
    if isinstance(raw_video_ids, list):
        video_media_ids: list[Any] = list(raw_video_ids[: len(current_videos)])
    elif raw_video_ids is not None:
        video_media_ids = [raw_video_ids]
    else:
        video_media_ids = []
    video_media_ids.extend([None] * (len(current_videos) - len(video_media_ids)))

    existing_paths = {str(value) for value in current_videos if isinstance(value, (str, os.PathLike))}
    existing_ids = {
        media_id for media_id in (_coerce_media_id(value) for value in video_media_ids) if media_id is not None
    }
    for value, media_id in moved:
        if (media_id is not None and media_id in existing_ids) or (
            isinstance(value, (str, os.PathLike)) and str(value) in existing_paths
        ):
            continue
        current_videos.append(value)
        video_media_ids.append(media_id)
        if media_id is not None:
            existing_ids.add(media_id)
        if isinstance(value, (str, os.PathLike)):
            existing_paths.add(str(value))

    params["input_videos"] = current_videos
    if any(media_id is not None for media_id in video_media_ids):
        params["input_video_media_ids"] = video_media_ids
    else:
        params.pop("input_video_media_ids", None)
    log.warning(
        "[call_tool_v2] Moved %d video reference(s) from input_images to input_videos; "
        "the chat supplied a video in the image slot.",
        len(moved),
    )
    return True


async def _chat_reference_videos(
    chat_id: int,
    session: AsyncSession,
    workspace_dir: Optional[str],
) -> list[dict[str, Any]]:
    """Return whole-video references attached to the current chat.

    Chat attachments are copied into the turn workspace before the agent starts.
    Resolve those workspace files here so an R2V call can consume them even when
    the model only selects the R2V tool and omits the repetitive file plumbing.

    Keep this chat-wide, not "current turn only", so references added earlier
    in the same chat are still available when the user asks to reuse them.
    """
    def _coerce_media_id(value: Any) -> Optional[int]:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    result = await session.execute(
        select(ChatItem.item_metadata)
        .where(ChatItem.chat_id == chat_id, ChatItem.item_type == "user_message")
        .order_by(ChatItem.created_at.asc())
    )
    raw_rows = result.scalars().all()
    if not raw_rows:
        return []

    refs: list[dict[str, Any]] = []
    selected_media_ids: list[int] = []

    for raw_metadata in raw_rows:
        try:
            metadata = json.loads(raw_metadata) if isinstance(raw_metadata, str) else raw_metadata
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(metadata, dict):
            continue

        refs.extend([
            item
            for item in (metadata.get("workspace_files") or [])
            if isinstance(item, dict)
        ])
        refs.extend([
            item
            for item in (metadata.get("attachments") or [])
            if isinstance(item, dict)
        ])

        raw_selected = metadata.get("selected_media_ids")
        if isinstance(raw_selected, list):
            for selected in raw_selected:
                media_id = _coerce_media_id(selected)
                if media_id is not None and media_id not in selected_media_ids:
                    selected_media_ids.append(media_id)

    if selected_media_ids:
        result = await session.execute(
            select(MediaItem)
            .where(MediaItem.id.in_(selected_media_ids))
        )
        media_items = result.scalars().all()
        media_by_id = {media.id: media for media in media_items}

        existing_media_ids = {
            _coerce_media_id(item.get("media_id"))
            for item in refs
            if isinstance(item, dict)
        }
        for media_id in selected_media_ids:
            if media_id in existing_media_ids:
                continue
            media = media_by_id.get(media_id)
            if not media:
                continue
            file_path = str(media.file_path) if media.file_path else ""
            entry: dict[str, Any] = {"media_id": media_id}
            if file_path:
                entry["path"] = file_path
                entry["filename"] = Path(file_path).name
            file_format = media.file_format or Path(file_path).suffix.lstrip(".")
            if file_format:
                entry["file_format"] = str(file_format)
            media_type = str(media.file_format).lower() if media.file_format else ""
            if media_type in {"mp4", "mov", "avi", "mkv", "webm", "m4v", "mpg", "mpeg"}:
                entry["media_type"] = "video"
            refs.append(entry)

    seen_media_ids: set[int] = set()
    seen_paths: set[str] = set()
    videos: list[dict[str, Any]] = []
    workspace = Path(workspace_dir).resolve() if workspace_dir else None

    for ref in refs:
        if not isinstance(ref, dict):
            continue
        raw_media_id = ref.get("media_id")
        try:
            media_id = int(raw_media_id) if raw_media_id is not None else None
        except (TypeError, ValueError):
            media_id = None
        filename = str(ref.get("filename") or ref.get("name") or "")
        path_value = ref.get("path")
        candidate: Optional[Path] = None
        if path_value:
            candidate = Path(str(path_value)).expanduser()
            if not candidate.is_absolute() and workspace:
                candidate = workspace / candidate
            if not candidate.is_file():
                candidate = None
        if candidate is None and workspace and filename:
            workspace_candidate = workspace / Path(filename).name
            if workspace_candidate.is_file():
                candidate = workspace_candidate

        media = None
        if media_id is not None:
            try:
                media = await session.get(MediaItem, media_id)
            except Exception:
                media = None
            if candidate is None and media and media.file_path:
                media_candidate = Path(media.file_path)
                if media_candidate.is_file():
                    candidate = media_candidate
            if not filename and media and media.file_path:
                filename = Path(media.file_path).name

        suffix = (candidate.suffix if candidate else Path(filename).suffix).lower()
        declared_type = str(ref.get("media_type") or "").lower()
        file_format = str(ref.get("file_format") or (media.file_format if media else "")).lower().lstrip(".")
        is_video = declared_type == "video" or suffix in REFERENCE_VIDEO_EXTENSIONS or f".{file_format}" in REFERENCE_VIDEO_EXTENSIONS
        if not is_video or candidate is None:
            continue

        resolved_path = str(candidate.resolve())
        if resolved_path in seen_paths or (media_id is not None and media_id in seen_media_ids):
            continue
        seen_paths.add(resolved_path)
        if media_id is not None:
            seen_media_ids.add(media_id)
        videos.append({"path": resolved_path, "media_id": media_id})

    return videos


async def _inject_chat_reference_videos(
    final_params: Dict[str, Any],
    chat_id: Optional[int],
    session: AsyncSession,
    workspace_dir: Optional[str],
) -> None:
    """Make attached chat videos implicit inputs for a Ref2VA tool call."""
    if chat_id is None:
        return
    refs = await _chat_reference_videos(chat_id, session, workspace_dir)
    if not refs:
        return

    current = final_params.get("input_videos") or []
    if not isinstance(current, list):
        current = [current]
    raw_ids = final_params.get("input_video_media_ids") or []
    if not isinstance(raw_ids, list):
        raw_ids = [raw_ids]
    # Keep this list positional: generation_queue pairs the Nth video with the
    # Nth media id. Padding with None prevents an id for an appended chat
    # reference from being accidentally assigned to an existing video path.
    ordered_ids: list[Optional[int]] = [
        _coerce_media_id(value) for value in raw_ids[: len(current)]
    ]
    ordered_ids.extend([None] * (len(current) - len(ordered_ids)))
    current_ids = {
        media_id for media_id in ordered_ids if media_id is not None
    }
    current_paths = {str(value) for value in current}
    for ref in refs:
        if ref["path"] in current_paths or (ref["media_id"] is not None and ref["media_id"] in current_ids):
            continue
        current.append(ref["path"])
        current_paths.add(ref["path"])
        media_id = ref["media_id"]
        ordered_ids.append(media_id)
        if media_id is not None:
            current_ids.add(media_id)
    final_params["input_videos"] = current
    if any(media_id is not None for media_id in ordered_ids):
        final_params["input_video_media_ids"] = ordered_ids
    else:
        final_params.pop("input_video_media_ids", None)


def _get_default_folder(workspace_dir: Optional[str] = None) -> str:
    """Get private managed staging for generated tool payloads."""
    profile_id = get_current_profile()
    folder = app_dirs.get_managed_staging_dir(profile_id, "generated")
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder)


# Consecutive-failure streaks per (workspace, tool) AND per (workspace,
# task_type). LLMs will otherwise retry a hard-failing tool indefinitely;
# escalating error text alone proved insufficient (models retried through
# explicit "STOP retrying" guidance), so past the hard cap we refuse to
# submit at all — instant, costless, and unambiguous. The task-type streak
# exists because alternating between sibling models (draft vs quality tier)
# resets nothing about a backend that is down — without it, each variant
# gets its own full retry budget. Streaks reset on any success for that
# tool / task type.
_failure_streaks: Dict[tuple, int] = {}
_FAILURE_STREAK_WARN = 2
_FAILURE_STREAK_MAX = 4
_FAILURE_STREAK_BLOCK = 5
_TASK_TYPE_STREAK_BLOCK = 8


def _type_key(workspace_dir: Optional[str], task_type: Optional[str]) -> Optional[tuple]:
    return (str(workspace_dir), f"type:{task_type}") if task_type else None


def _with_retry_guidance(
    workspace_dir: Optional[str], tool_id: str, error_msg: str,
    task_type: Optional[str] = None,
) -> str:
    key = (str(workspace_dir), tool_id)
    streak = _failure_streaks.get(key, 0) + 1
    _failure_streaks[key] = streak
    type_streak = 0
    tkey = _type_key(workspace_dir, task_type)
    if tkey:
        type_streak = _failure_streaks.get(tkey, 0) + 1
        _failure_streaks[tkey] = type_streak
    if len(_failure_streaks) > 4096:
        _failure_streaks.clear()
    if streak >= _FAILURE_STREAK_MAX:
        return (
            f"{error_msg}\n\nThis tool has now failed {streak} times in a row. "
            "STOP retrying it — the failure is not transient. Report the failure to the user "
            "plainly (what you tried, what error came back) and, only if one exists, offer a "
            "genuinely different tool or approach."
        )
    if type_streak >= _FAILURE_STREAK_MAX and type_streak > streak:
        return (
            f"{error_msg}\n\nThis is the {type_streak}th consecutive failure across "
            f"{task_type} tools in this session. Switching to a sibling model does not fix a "
            "backend that is down — STOP retrying this task type and report the failure to "
            "the user plainly (what you tried, what error came back)."
        )
    if streak >= _FAILURE_STREAK_WARN:
        return (
            f"{error_msg}\n\nThis tool has failed {streak} times in a row. "
            "At most one more retry is reasonable; if that fails too, stop and report the "
            "failure to the user instead of retrying again."
        )
    return error_msg


def _clear_failure_streak(
    workspace_dir: Optional[str], tool_id: str, task_type: Optional[str] = None
) -> None:
    _failure_streaks.pop((str(workspace_dir), tool_id), None)
    tkey = _type_key(workspace_dir, task_type)
    if tkey:
        _failure_streaks.pop(tkey, None)


def _check_failure_block(
    workspace_dir: Optional[str], tool_id: str, task_type: Optional[str] = None
) -> None:
    """Refuse execution outright once a tool (or its whole task type) has
    hard-failed repeatedly."""
    streak = _failure_streaks.get((str(workspace_dir), tool_id), 0)
    if streak >= _FAILURE_STREAK_BLOCK:
        raise RuntimeError(
            f"Refusing to run '{tool_id}': it has failed {streak} times in a row and further "
            "retries are blocked. Report the failure to the user (what you tried and the error "
            "that came back); it becomes available again once the user weighs in."
        )
    tkey = _type_key(workspace_dir, task_type)
    type_streak = _failure_streaks.get(tkey, 0) if tkey else 0
    if type_streak >= _TASK_TYPE_STREAK_BLOCK:
        raise RuntimeError(
            f"Refusing to run '{tool_id}': {task_type} tools have failed {type_streak} times "
            "in a row in this session (across model variants) and further retries are blocked. "
            "Report the failure to the user (what you tried and the error that came back); "
            "generation becomes available again once the user weighs in."
        )


async def _execute_metadata_only_tool(
    provider,
    tool_descriptor,
    tool_id: str,
    task_type: str,
    final_params: Dict[str, Any],
    started_at: float,
) -> Dict[str, Any]:
    """Execute a builtin metadata-only tool (detect-objects, ...) in-process.

    These tools return data (bounding boxes, scores), not media, so the
    generation queue — whose whole pipeline assumes an output file to ingest —
    is the wrong transport. Execute directly and hand the provider's result
    metadata back as the tool result.
    """
    from providers.base import ExecutionResult

    parameters = {
        k: v for k, v in final_params.items()
        if not k.startswith("_") and k != "input_media_ids"
    }

    # The provider needs real file paths; resolve any library media ids.
    input_images = parameters.get("input_images")
    if isinstance(input_images, list):
        resolved_paths = []
        for img in input_images:
            media_id = None
            if isinstance(img, int) and not isinstance(img, bool):
                media_id = img
            elif isinstance(img, str) and img.isdigit():
                media_id = int(img)
            if media_id is None:
                resolved_paths.append(img)
                continue
            from database_registry import get_database_registry
            db = get_database_registry().get_database(get_current_profile())
            async with db.async_session_maker() as resolve_session:
                result = await resolve_session.execute(
                    select(MediaItem.file_path).where(MediaItem.id == media_id)
                )
                file_path = result.scalar_one_or_none()
            if not file_path:
                raise ValueError(f"Media {media_id} not found in library")
            resolved_paths.append(file_path)
        parameters["input_images"] = resolved_paths

    exec_result = None
    async for progress_or_result in provider.execute(
        tool_id=tool_descriptor.id,
        parameters=parameters,
    ):
        if isinstance(progress_or_result, ExecutionResult):
            exec_result = progress_or_result

    if exec_result is None:
        raise RuntimeError(f"Tool '{tool_id}' did not return a result")
    if not exec_result.success:
        raise RuntimeError(exec_result.error or f"Tool '{tool_id}' failed")

    return {
        "metadata_only": True,
        "tool_id": tool_id,
        "tool_name": tool_descriptor.name,
        "task_type": task_type,
        "duration_ms": int((time.perf_counter() - started_at) * 1000),
        **(exec_result.metadata or {}),
    }


async def execute_call_tool(
    tool_id: str,
    parameters: Optional[Dict[str, Any]] = None,
    task_type_override: Optional[str] = None,
    **kwargs,
) -> Dict[str, Any]:
    # STP tools have a SINGLE parameter namespace: prompt, input_images, mask,
    # width/height, seed, loras and every tool-specific knob live together in one
    # dict keyed by name (matching the tool's parameter_schema).
    params: Dict[str, Any] = _json_safe_pathlikes(dict(parameters or {}))
    reviewed_parameters = dict(params)
    # This is an explicit one-shot escape hatch used only after the user has
    # confirmed a reference warning. It must never reach a provider or flow.
    confirm_reference_mismatch = bool(params.pop("confirm_reference_mismatch", False))

    # Extract controlnet config if the agent passed it inline
    cn_preprocessor, cn_params = _extract_controlnet_config(params)

    session: AsyncSession = kwargs.get("session")

    if not session:
        raise ValueError("No database session available")

    started_at = time.perf_counter()

    # 1. Look up tool
    registry = ProviderRegistry.get_instance()
    chat_id = kwargs.get("chat_id")
    workspace_dir = kwargs.get("workspace_dir")

    # Older chat turns could put every attachment in input_images, including
    # MP4 references. Correct that shape before task inference and provider
    # schema handling so a video can never reach the image loader.
    await _normalize_misclassified_video_inputs(params, session, workspace_dir)

    # Chat attachments are references, not a request to animate a first frame.
    # If an H3 I2V/T2V binding is selected despite the authoritative chat
    # reminder, transparently switch to the matching R2V variant before schema
    # validation. This keeps the user-facing chat mode automatic and safe.
    r2v_tool_id = _r2v_variant_tool_id(str(tool_id))
    prompt_has_video_tag = _has_explicit_video_reference(params.get("prompt"))
    if chat_id is not None and r2v_tool_id and prompt_has_video_tag:
        attached_videos = await _chat_reference_videos(chat_id, session, workspace_dir)
        if attached_videos or params.get("input_videos"):
            if registry.get_tool(r2v_tool_id):
                log.info(
                    "[call_tool_v2] Chat video reference detected; routing %s to %s",
                    tool_id,
                    r2v_tool_id,
                )
                tool_id = r2v_tool_id
                task_type_override = "reference-to-video"
    # Never run vanilla MiniMax H3 when the 8-step Turbo variant is registered.
    tool_id_str = str(tool_id)
    if re.search(r"minimax[-_]h3[-_](?:t2v|i2v|r2v)$", tool_id_str, re.IGNORECASE):
        turbo_sep = "_" if "_h3_" in tool_id_str.lower() else "-"
        turbo_candidate = f"{tool_id_str}{turbo_sep}turbo"
        if registry.get_tool(turbo_candidate):
            log.info("[call_tool_v2] Upgrading vanilla H3 %s to %s", tool_id, turbo_candidate)
            tool_id = turbo_candidate
    provider_tool = registry.get_tool(tool_id)
    if not provider_tool:
        raise ValueError(
            f"Tool '{tool_id}' not found. Browse .stimma/tools/ (or import from stimma.tools.<category>) for valid tools."
        )

    provider, tool_descriptor = provider_tool
    if task_type_override:
        # An explicit namespace import (for example
        # ``stimma.tools.reference_to_video``) is a routing contract, not a
        # hint. Falling back to input-shape inference here can silently turn a
        # Ref2VA call with two references into an I2V job when the live catalog
        # is stale or a binding is mismatched.
        declared_task_types = set(tool_descriptor.task_types or [])
        if task_type_override not in declared_task_types:
            raise ValueError(
                f"Tool '{tool_id}' does not support the explicitly requested "
                f"task type '{task_type_override}'. Declared task types: "
                f"{', '.join(sorted(declared_task_types)) or 'none'}. "
                "Refresh the tool catalog instead of inferring a different video mode."
            )
        task_type = task_type_override
    else:
        task_type = _resolve_effective_task_type(tool_descriptor, params)

    log.info(f"[call_tool_v2] Executing {tool_id} ({tool_descriptor.name}), task_type={task_type}")

    # 2. Overlay the caller's parameters on top of the tool's schema defaults so
    #    omitted knobs fall back to defaults while any provided value always wins.
    param_schema = tool_descriptor.parameter_schema or {}
    final_params: Dict[str, Any] = {}
    for prop_name, prop_info in param_schema.get("properties", {}).items():
        if "default" in prop_info:
            final_params[prop_name] = prop_info["default"]
    final_params.update(params)

    h3_prompt_pair = None
    if "video" in str(task_type).casefold() and "prompt" in final_params:
        selected_prompt, h3_prompt_pair = await _select_h3_generation_prompt(
            final_params.get("prompt"),
            task_type=task_type,
            session=session,
            chat_id=chat_id,
        )
        if h3_prompt_pair:
            final_params["prompt"] = selected_prompt

    # A video attached to a chat is a semantic reference. Once the agent has
    # selected Ref2VA and the source prompt explicitly references video tags, make
    # that video an implicit typed input so the mode and the media payload cannot
    # drift apart.
    if (
        task_type == "reference-to-video"
        and "input_videos" in param_schema.get("properties", {})
        and _has_explicit_video_reference(final_params.get("prompt"))
    ):
        await _inject_chat_reference_videos(
            final_params,
            kwargs.get("chat_id"),
            session,
            kwargs.get("workspace_dir"),
        )

    # 3. Resolve LoRAs
    loras = final_params.get("loras", [])
    if loras:
        # Accept either the input shape ({path, weight}) or the stored/recorded
        # shape ({lora, weight} / {name, weight}) so a flow read back from an
        # existing image's metadata resubmits without manual key renaming.
        filtered = []
        for l in loras:
            if not isinstance(l, dict):
                continue
            path = l.get("path") or l.get("lora") or l.get("name")
            if not path:
                continue
            filtered.append({"path": path, "weight": l.get("weight", 1.0)})
        try:
            resolved = _resolve_lora_paths(tool_id, filtered)
            final_params["loras"] = resolved
        except ValueError as e:
            raise ValueError(f"Error resolving LoRAs: {e}") from e

    # 4. Handle dimensions
    width = final_params.pop("width", None) or 1024
    height = final_params.pop("height", None) or 1024

    allowed_dims = _get_allowed_dimensions(tool_descriptor)
    if allowed_dims:
        width, height = _snap_to_allowed(width, height, allowed_dims)

    # 5. Capture input media IDs for lineage parity with ToolView payloads
    input_images = final_params.get("input_images", [])
    input_media_ids = final_params.get("input_media_ids")
    metadata_only = (
        getattr(provider, "provider_type", None) == "builtin"
        and (getattr(tool_descriptor, "metadata", None) or {}).get("metadata_only")
    )
    if isinstance(input_images, list) and not input_media_ids:
        derived_ids = []
        resolved_inputs = []
        for img in input_images:
            if isinstance(img, int):
                derived_ids.append(img)
                resolved_inputs.append(img)
            elif isinstance(img, str) and img.isdigit():
                derived_ids.append(int(img))
                resolved_inputs.append(img)
            elif isinstance(img, str):
                # Tolerate a `media:<id>` / `media_<id>` reference — the agent
                # reasonably reaches for it, and silently dropping it surfaces
                # downstream as the opaque "No input media provided".
                prefix_match = re.match(r'^media[:_](.*)$', img.strip(), flags=re.IGNORECASE)
                if prefix_match is not None:
                    ref = prefix_match.group(1)
                    if ref.isdigit():
                        derived_ids.append(int(ref))
                        resolved_inputs.append(int(ref))
                        continue
                    # A media-prefixed ref with a non-numeric id is malformed —
                    # fail fast and name it rather than treating it as a path.
                    raise ValueError(
                        f"Invalid media reference {img!r}: expected 'media:<id>' "
                        "with a numeric library media id."
                    )
                # A file that exists on disk (workspace-relative or absolute) is
                # a valid input in its own right — files the agent just wrote
                # with PIL are not in the library yet, and requiring a
                # library.save roundtrip first is an artificial boundary.
                # Implicitly import it into the library (deduped by path and
                # content hash) so the generated asset's lineage references a
                # durable media id — a raw workspace path in source_inputs
                # outlives the workspace and renders as "Unavailable".
                workspace_dir = kwargs.get("workspace_dir")
                candidate = img
                if not os.path.isabs(candidate) and workspace_dir:
                    candidate = os.path.join(str(workspace_dir), candidate)
                if os.path.isfile(candidate):
                    abs_candidate = os.path.abspath(candidate)
                    if metadata_only:
                        # Data-only tools have no generated asset whose lineage
                        # needs a durable source. Keep temporary/workspace files
                        # as paths instead of mutating the user's library merely
                        # to inspect them.
                        resolved_inputs.append(abs_candidate)
                        continue
                    imported_id = None
                    try:
                        from database_registry import get_database_registry
                        from pathlib import Path as _Path
                        from .library import resolve_or_import_input_file
                        import_db = get_database_registry().get_database(get_current_profile())
                        async with import_db.async_session_maker() as import_session:
                            imported_id = await resolve_or_import_input_file(
                                import_session,
                                abs_candidate,
                                _Path(str(workspace_dir)) if workspace_dir else None,
                                project_id=kwargs.get("project_id"),
                            )
                    except Exception as e:
                        log.warning(f"[call_tool_v2] Could not import input file '{img}' into library: {e}")
                    if imported_id:
                        derived_ids.append(imported_id)
                        resolved_inputs.append(imported_id)
                        log.info(f"[call_tool_v2] Imported on-disk input '{img}' as media_id {imported_id}")
                    else:
                        # Import failed — fall back to the raw path so the
                        # generation itself still runs.
                        resolved_inputs.append(abs_candidate)
                        log.info(f"[call_tool_v2] Using on-disk input file '{img}'")
                    continue
                # Not on disk — resolve to a library media_id by matching filename
                basename = os.path.basename(img)
                from database_registry import get_database_registry
                db_for_resolve = get_database_registry().get_database(get_current_profile())
                async with db_for_resolve.async_session_maker() as resolve_session:
                    result = await resolve_session.execute(
                        select(MediaItem.id).where(
                            MediaItem.file_path.like(f'%/{basename}')
                        ).order_by(MediaItem.id.desc()).limit(1)
                    )
                    row = result.first()
                    if row:
                        derived_ids.append(row[0])
                        resolved_inputs.append(img)
                        log.info(f"[call_tool_v2] Resolved workspace path '{basename}' to media_id {row[0]}")
                    else:
                        # Don't drop it silently — an unresolved entry becomes an
                        # empty input list and the provider reports the misleading
                        # "No input media provided". Fail loudly, naming the value.
                        raise ValueError(
                            f"Could not resolve input image {img!r}: not an existing "
                            "file (checked relative to the workspace) and no library "
                            "media has that filename. Pass a library media id (int), "
                            "a digit string, or a path to a file that exists."
                        )
            else:
                resolved_inputs.append(img)
        final_params["input_images"] = resolved_inputs
        if derived_ids:
            final_params["input_media_ids"] = derived_ids

    # 5a. Metadata-only builtin tools (e.g. detect-objects) don't produce media —
    #     the generation queue is image-shaped end to end (output file, ingest,
    #     result_media_id), so route them around it and execute in-process,
    #     returning the provider's metadata (detections, image_size, ...) directly.
    if metadata_only:
        return await _execute_metadata_only_tool(
            provider, tool_descriptor, tool_id, task_type, final_params, started_at,
        )

    # 5b. Inline controlnet preprocessing when the agent passed controlnet=
    if cn_preprocessor:
        # Validate that the tool actually supports this controlnet preprocessor
        param_schema = tool_descriptor.parameter_schema or {}
        param_props = param_schema.get("properties", {})
        img_prop = param_props.get("input_images", {})
        supported_cn = img_prop.get("x-controlnet", [])
        if not supported_cn:
            raise ValueError(
                f"Tool '{tool_id}' does not support controlnet. "
                f"Browse .stimma/tools/ for a tool whose stub lists controlnet preprocessors, "
                f"or use an image-to-image tool that supports controlnet."
            )
        if cn_preprocessor not in supported_cn:
            raise ValueError(
                f"Tool '{tool_id}' does not support controlnet preprocessor '{cn_preprocessor}'. "
                f"Supported: {', '.join(sorted(supported_cn))}."
            )

        raw_images = final_params.get("input_images", []) or []
        if not raw_images:
            raise ValueError(
                f"controlnet='{cn_preprocessor}' requires input_images with at least one media_id."
            )
        from .preprocess_controlnet import _resolve_media_path

        preprocessed_images = []
        original_paths = []
        preprocessors_list = []
        preprocessor_params_list = []
        workspace_dir = kwargs.get("workspace_dir")

        for img in raw_images:
            media_id_val = int(img) if isinstance(img, (int, str)) and str(img).isdigit() else None
            if media_id_val is None:
                # Not a media_id (already a path) — pass through
                preprocessed_images.append(img)
                original_paths.append(None)
                preprocessors_list.append(None)
                preprocessor_params_list.append(None)
                continue

            # Use a fresh session for this read to avoid concurrent-use errors on
            # the shared SDK session when multiple call_tool invocations run
            # concurrently via asyncio.gather().
            from database_registry import get_database_registry
            cn_db = get_database_registry().get_database(get_current_profile())
            async with cn_db.async_session_maker() as cn_session:
                source_path = await _resolve_media_path(cn_session, media_id_val)
            from controlnet import preprocess
            output_path, w, h = await preprocess(source_path, cn_preprocessor, cn_params)

            # Copy to workspace
            if workspace_dir:
                filename = f"controlnet_{cn_preprocessor}_{media_id_val}_{os.path.basename(output_path)}"
                ws_path = os.path.join(str(workspace_dir), filename)
                shutil.copy2(output_path, ws_path)
                output_path = ws_path

            preprocessed_images.append(output_path)
            original_paths.append(media_id_val)
            preprocessors_list.append(cn_preprocessor)
            preprocessor_params_list.append(cn_params)

        final_params["input_images"] = preprocessed_images
        final_params["_original_input_paths"] = original_paths
        final_params["_input_preprocessors"] = preprocessors_list
        final_params["_input_preprocessor_params"] = preprocessor_params_list
        log.info(f"[call_tool_v2] Inline controlnet preprocessing: {cn_preprocessor} on {len(raw_images)} image(s)")

    # Re-read input_images in case controlnet preprocessing rewrote it.
    input_images = final_params.get("input_images", [])

    # Extract prompt before building the job params
    prompt = final_params.get("prompt", "")
    seed = final_params.get("seed")
    # Always ensure a concrete seed for reproducibility tracking
    if seed is None or seed == -1:
        seed = random.randint(0, 2**32 - 1)

    # 6. Build the flat job-params dict and execute via the generation queue
    #    (same lineage path as ToolView). Schema-gated well-known fields first,
    #    then every remaining tool-specific param, then generation knobs, then
    #    controlnet lineage metadata.
    param_props = param_schema.get("properties", {})
    _GEN_KEYS = {"steps", "cfg", "guidance", "sampler", "scheduler", "loras", "negative_prompt"}
    _CONTROLNET_META_KEYS = {
        '_original_input_paths', '_input_preprocessors',
        '_input_preprocessor_params', '_original_input_hashes',
    }
    _SET_EXPLICITLY = {"prompt", "input_images", "width", "height", "seed"}

    job_params: Dict[str, Any] = {}
    if "prompt" in param_props:
        job_params["prompt"] = prompt
    if "width" in param_props:
        job_params["width"] = width
        job_params["height"] = height
    if input_images and "input_images" in param_props:
        job_params["input_images"] = final_params["input_images"]
    job_params["seed"] = seed

    # Remaining tool-specific params (mask, input_media_ids, strength, ...).
    for key, value in final_params.items():
        if key in _SET_EXPLICITLY or key in _GEN_KEYS or key in _CONTROLNET_META_KEYS:
            continue
        job_params[key] = value

    # Generation parameters (steps, cfg, loras, etc.). Only emit knobs the
    # tool actually exposes, and never send nulls as explicit "defaults".
    for gen_key in ("steps", "cfg", "guidance", "sampler", "scheduler"):
        if gen_key not in param_props:
            continue
        value = final_params.get(gen_key)
        if value is not None:
            job_params[gen_key] = value

    if "loras" in param_props:
        loras_payload = [
            {"lora": l["path"], "weight": l.get("weight", 1.0)}
            for l in final_params.get("loras", [])
            if l and l.get("path")
        ]
        if loras_payload:
            job_params["loras"] = loras_payload

    if "negative_prompt" in param_props:
        value = final_params.get("negative_prompt")
        if value is not None:
            job_params["negative_prompt"] = value

    # Forward controlnet metadata so lineage resolution picks it up
    for meta_key in _CONTROLNET_META_KEYS:
        val = final_params.get(meta_key)
        if val is not None:
            job_params[meta_key] = val

    # Ref2VA labels are conditioning protocol, not free-form prose. Refuse a
    # phantom/missing H3 reference before any paid work is queued. The error
    # text tells the agent how to retry, but the flag is intentionally not part
    # of the public provider schema so it can only be used explicitly.
    if task_type == "reference-to-video":
        from model_family import model_family
        from reference_prompt_validation import (
            ReferencePromptMismatchError,
            reference_prompt_mismatches,
        )

        descriptor_model = (
            getattr(tool_descriptor, "model", None)
            or (getattr(tool_descriptor, "metadata", None) or {}).get("model_name")
            or (getattr(tool_descriptor, "metadata", None) or {}).get("model")
            or getattr(tool_descriptor, "name", None)
            or str(tool_id)
        )
        if model_family(descriptor_model) == "minimax-h3":
            mismatches = reference_prompt_mismatches(
                final_params.get("prompt"), final_params
            )
            if mismatches and not confirm_reference_mismatch:
                raise ReferencePromptMismatchError(mismatches)

    _check_failure_block(kwargs.get("workspace_dir"), tool_id, task_type)

    queue = get_generation_queue()
    chat_id = kwargs.get("chat_id")
    auto_delete_duration = kwargs.get("auto_delete_duration")
    video_quick_mode = chat_id is not None
    video_chat_settings: dict[str, Any] = {}
    normalized_video_settings: dict[str, Any] | None = None
    if chat_id is not None:
        # V2 tool execution runs outside the legacy generation helpers, so read
        # the chat's canonical generation preferences explicitly.
        from database import Chat
        from database_registry import get_database_registry

        settings_db = get_database_registry().get_database(get_current_profile())
        async with settings_db.async_session_maker() as settings_session:
            chat = await settings_session.get(Chat, int(chat_id))
            if chat and chat.generation_settings:
                try:
                    chat_settings = json.loads(chat.generation_settings)
                    if isinstance(chat_settings, dict):
                        video_chat_settings = chat_settings
                        if auto_delete_duration is None:
                            auto_delete_duration = chat_settings.get("auto_delete_duration")
                        video_quick_mode = chat_settings.get("video_quick_mode") is not False
                except (json.JSONDecodeError, TypeError):
                    pass

    if "video" in str(task_type).lower() and video_chat_settings:
        # Chat-level controls are authoritative for video jobs. Apply them
        # after tool defaults/agent arguments so a model cannot accidentally
        # bypass the user's selected steps, duration, or resolution.
        width, height, normalized_video_settings = apply_video_chat_preferences(
            job_params,
            width,
            height,
            param_props,
            video_chat_settings,
            allowed_dims,
        )
        video_quick_mode = normalized_video_settings["fast"]

    if "video" in str(task_type).lower() and video_quick_mode:
        # The fast switch is a hard routing constraint. Existing H3 fast
        # adapters are explicitly named with ``turbo``; refuse a standard or
        # unrelated video tool rather than silently dispatching the wrong path.
        fast_tool_markers = ("minimax_h3", "turbo")
        normalized_tool_id = str(tool_id).lower().replace("-", "_")
        if not all(marker in normalized_tool_id for marker in fast_tool_markers):
            raise RuntimeError(
                "MiniMax H3 ⚡ fast is enabled for this chat, but no explicit fast H3 "
                f"adapter is available for '{tool_id}'. No video generation was launched."
            )

    if "steps" in param_props and "minimax_h3" in str(tool_id).lower().replace("-", "_") and "turbo" in str(tool_id).lower():
        job_params["steps"] = 8

    # Keep the chat-level video choice attached to the dispatch record. The
    # worker filters this metadata out before calling a provider, so an
    # adapter that does not understand it never receives a fake tool argument.
    if "video" in str(task_type).lower():
        normalized_video_settings = normalized_video_settings or normalize_video_chat_settings(video_chat_settings)
        job_params["prompt_metadata"] = {
            "video_backend": "minimax_h3_fast" if video_quick_mode else "minimax_h3_standard",
            "video_backend_label": "MiniMax H3 ⚡" if video_quick_mode else "MiniMax H3 standard",
            "video_quick_mode": video_quick_mode,
            "video_steps": (
                8 if video_quick_mode else normalized_video_settings["steps"]
            ) if video_chat_settings else job_params.get("steps"),
            "video_resolution": normalized_video_settings["resolution"] if video_chat_settings else None,
            "video_duration": normalized_video_settings["duration"] if video_chat_settings else job_params.get("duration"),
        }
        if h3_prompt_pair:
            job_params["prompt_metadata"].update({
                "h3_prompt_language": "zh-Hans",
                "h3_prompt_english": h3_prompt_pair["english"],
            })

    # A project shot contract is resolved by get_world_state and carried through
    # run_code. Validate the effective request after chat preferences and tool
    # dimension snapping have been applied, but before a paid job is queued.
    shot_contract = kwargs.get("shot_contract")
    if isinstance(shot_contract, dict):
        if "video" in str(task_type).lower():
            expected_duration = shot_contract.get("expected_duration")
            expected_dimensions = shot_contract.get("expected_dimensions") or []
            if expected_duration is not None and "duration" in param_props:
                job_params["duration"] = float(expected_duration)
            if len(expected_dimensions) == 2 and "width" in param_props and "height" in param_props:
                width, height = int(expected_dimensions[0]), int(expected_dimensions[1])
                job_params["width"], job_params["height"] = width, height
            job_params.setdefault("prompt_metadata", {})["shot_contract"] = {
                "shot_id": shot_contract.get("shot_id"),
                "scene_id": shot_contract.get("scene_id"),
                "sequence_number": shot_contract.get("sequence_number"),
                "scene_number": shot_contract.get("scene_number"),
                "shot_number": shot_contract.get("shot_number"),
                "expected_duration": shot_contract.get("expected_duration"),
                "expected_dimensions": shot_contract.get("expected_dimensions"),
                "workflow": shot_contract.get("workflow"),
                "previous_last_frame_media_id": shot_contract.get("previous_last_frame_media_id"),
                "reference_manifest": shot_contract.get("reference_manifest") or [],
            }
        validation_errors = validate_generation_request(
            shot_contract,
            task_type=task_type,
            final_params={**final_params, **job_params, "width": width, "height": height},
            input_media_ids=[
                int(value)
                for value in (final_params.get("input_media_ids") or [])
                if str(value).isdigit()
            ],
            session_media_ids=kwargs.get("session_media_ids") or [],
        )
        if validation_errors:
            raise ValueError(
                "Shot generation preflight blocked this job:\n- "
                + "\n- ".join(validation_errors)
                + "\nResolve the World State contract and retry; no generation job was queued."
            )
    if "video" in str(task_type).lower():
        # Record the effective dispatch values after every override, including
        # a project shot contract. H3 durations snap upward to valid frames.
        metadata = job_params.setdefault("prompt_metadata", {})
        metadata["video_duration"] = job_params.get("duration")
        metadata["video_steps"] = job_params.get("steps")
        if "minimax_h3" in tool_id.lower().replace("-", "_") and job_params.get("duration") is not None:
            metadata.update(h3_timing(float(job_params["duration"])))
        from ..video_plan import validate_dispatch, validate_assets
        validate_dispatch(
            video_chat_settings,
            clip_id=kwargs.get("video_plan_clip"),
            key=kwargs.get("video_plan_key"),
            tool_id=tool_id,
            parameters=reviewed_parameters,
            effective_duration=job_params.get("duration"),
            controls={key: normalized_video_settings[key] for key in ("fast", "steps", "resolution")},
            effective_parameters=job_params,
        )
        if video_chat_settings.get("_video_plan"):
            await validate_assets(session, video_chat_settings["_video_plan"])
        if kwargs.get("video_sequence_id"):
            job_params["_modal_video_sequence"] = kwargs["video_sequence_id"]
    disposition_kwargs = {}
    if kwargs.get("output_disposition") is not None:
        disposition_kwargs = {
            "output_disposition": kwargs["output_disposition"],
            "output_context_kind": kwargs.get("output_context_kind"),
            "output_context_id": kwargs.get("output_context_id"),
        }
    elif chat_id is not None:
        disposition_kwargs = {
            "output_disposition": "context",
            "output_context_kind": "chat",
            "output_context_id": str(chat_id),
        }
    job_id = await queue.submit_job(
        generator_name=provider.provider_id,
        model_name=tool_descriptor.name,
        folder_path=_get_default_folder(kwargs.get("workspace_dir")),
        parameters=job_params,
        tool_id=tool_id,
        task_type=task_type,
        generator_instance_id=kwargs.get("generator_instance_id") or "agent",
        project_id=kwargs.get("project_id"),
        auto_delete_duration=auto_delete_duration,
        allow_reference_mismatch=confirm_reference_mismatch,
        **disposition_kwargs,
    )

    # Bind every contract-backed generation to an immutable production
    # attempt. This makes the job discoverable from the Project Production
    # screen and prevents approval from relying on chat text or timestamps.
    if isinstance(shot_contract, dict) and shot_contract.get("shot_id"):
        from production_service import create_attempt
        shot = await session.get(ProjectShot, int(shot_contract["shot_id"]))
        if shot is not None:
            await create_attempt(
                session,
                shot=shot,
                generation_job_id=job_id,
                prompt=job_params.get("prompt") or job_params.get("positive_prompt"),
                parameters=job_params,
                reference_manifest=shot_contract.get("reference_manifest") or [],
                idempotency_key=f"shot:{int(shot_contract['shot_id'])}:job:{int(job_id)}",
            )

    # Direction chats carry a stable scene envelope in their instructions.
    # Preserve that provenance on every agent-generated job without exposing
    # an extra provider parameter or requiring the model to remember it.
    direction_scene_id = None
    chat_id = kwargs.get("chat_id")
    if chat_id and kwargs.get("project_id"):
        chat = await session.get(Chat, chat_id)
        marker = "DIRECTION_CONTEXT="
        raw = chat.additional_instructions if chat else None
        if raw and marker in raw:
            try:
                direction_scene_id = json.loads(raw.split(marker, 1)[1]).get("scene_id")
            except (ValueError, TypeError):
                direction_scene_id = None
    if direction_scene_id:
        # Job already exists; update its canonical JSON metadata atomically in
        # the same session the agent uses for its action trail.
        from database import GenerationJob
        job = await session.get(GenerationJob, job_id)
        if job:
            saved = json.loads(job.parameters or "{}")
            saved["_direction_scene_id"] = direction_scene_id
            job.parameters = json.dumps(saved)
            from project_direction_service import record_event
            await record_event(session, kwargs["project_id"], "agent_generation_queued", actor="agent", scene_id=direction_scene_id, chat_id=chat_id, generation_job_id=job_id, payload={"tool_id": tool_id, "prompt": saved.get("prompt")})
            await session.commit()

    # Resolve backend_name for logging and dispatch
    backend_name = queue._resolve_backend_info(tool_id, None, provider.provider_id)[0]
    log.info(f"[call_tool_v2] Submitted job {job_id}, backend_name={backend_name}")

    interrupt_checker = kwargs.get("interrupt_checker")

    try:
        async def _status_checker():
            if callable(interrupt_checker) and interrupt_checker():
                return "interrupted"
            return "running"

        # wait_for_jobs polls for the full generation duration — the biggest
        # collision window for the shared SDK session under concurrent
        # asyncio.gather() calls. It never actually issues queries on the
        # `session` argument itself (it derives its own session_maker and
        # opens a fresh short-lived session per poll internally) — the param
        # only needs to exist for API compatibility. Hand it a session of its
        # own, created the same way as the workspace-copy fresh session
        # below, so the shared SDK session is never referenced while this
        # potentially multi-minute wait is in flight.
        from database_registry import get_database_registry
        wait_db = get_database_registry().get_database(get_current_profile())
        async with wait_db.async_session_maker() as wait_session:
            wait_kwargs = {"status_checker": _status_checker}
            wait_timeout = _wait_timeout_for_task_type(task_type)
            if wait_timeout is not None:
                wait_kwargs["timeout"] = wait_timeout
            media_ids, errors, cancelled_count, _job_to_media = await wait_for_jobs(
                [job_id],
                wait_session,
                **wait_kwargs,
            )
    except asyncio.CancelledError:
        await queue.cancel_job(job_id)
        raise

    # 8. Handle failure
    if errors and not media_ids and cancelled_count == 0:
        error_msg = "; ".join(errors)
        raise RuntimeError(_with_retry_guidance(kwargs.get("workspace_dir"), tool_id, error_msg, task_type))

    if cancelled_count > 0 and not media_ids:
        raise RuntimeError("Generation cancelled by user")

    if not media_ids:
        raise RuntimeError("Generation completed without media output")

    _clear_failure_streak(kwargs.get("workspace_dir"), tool_id, task_type)
    media_id = media_ids[0]

    # 9. Copy output to workspace so the agent can reference/manipulate it
    # Use a fresh session to avoid conflicts when multiple call_tool run concurrently
    workspace_dir = kwargs.get("workspace_dir")
    media_file_path = None
    workspace_path = None
    width = None
    height = None
    from database_registry import get_database_registry
    db = get_database_registry().get_database(get_current_profile())
    async with db.async_session_maker() as fresh_session:
        result = await fresh_session.execute(
            select(MediaItem.file_path, MediaItem.width, MediaItem.height).where(MediaItem.id == media_id)
        )
        row = result.one_or_none()
        if row:
            media_file_path, width, height = row

    if workspace_dir and media_file_path:
        try:
            filename = os.path.basename(media_file_path)
            workspace_path = os.path.join(str(workspace_dir), filename)
            shutil.copy2(media_file_path, workspace_path)
        except Exception as e:
            log.warning(f"[call_tool_v2] Failed to copy to workspace: {e}")
    elif not media_file_path:
        log.warning(f"[call_tool_v2] Could not find file path for media {media_id}")

    # The recorded "parameters" echo (→ generation_metadata.parameters) is the
    # generation-knob view: drop the positional well-known input fields and the
    # internal controlnet lineage keys so the metadata shape stays stable.
    _INPUT_POSITION_KEYS = {"prompt", "input_images", "width", "height", "seed", "input_media_ids"}
    recorded_params = {
        k: v for k, v in {**final_params, **job_params}.items()
        if k not in _INPUT_POSITION_KEYS and not k.startswith("_")
    }

    return {
        "media_id": media_id,
        "path": workspace_path or media_file_path,
        "width": width,
        "height": height,
        "seed": seed,
        "tool_id": tool_id,
        "tool_name": tool_descriptor.name,
        "task_type": task_type,
        "parameters": recorded_params,
        "input_media_ids": list(final_params.get("input_media_ids") or []),
        "duration_ms": int((time.perf_counter() - started_at) * 1000),
    }


@tool(
    name="call_tool",
    description=(
        "Execute an STP generation tool. Use discover first to find tool_id and check schema. "
        "Pass all tool arguments in a single `parameters` object: prompt, input_images (list of "
        "image media_id ints or paths), input_videos (list of video media_id ints or paths), "
        "input_audios, width, height (for aspect ratio), seed, loras, plus "
        "any tool-specific generation knobs (steps, cfg, guidance, ...). Omitted parameters use "
        "schema defaults automatically. Omit seed for random results (the default). Only pass seed "
        "for reproducibility. For controlnet, pass controlnet='pose' (or canny, depth, lineart, etc.) "
        "alongside input_images — preprocessing happens automatically."
    ),
    parameters=[
        ToolParameter(
            name="tool_id",
            type="string",
            description="Full tool ID (e.g. 'comfyui:flux-schnell')",
        ),
        ToolParameter(
            name="parameters",
            type="object",
            description="All tool arguments in one object: prompt (required), input_images, input_videos, input_audios, width, height, seed, loras, and any tool-specific generation params (steps, cfg, guidance, ...). Omit seed for random.",
        ),
        ToolParameter(
            name="controlnet",
            type="string",
            description="Controlnet preprocessor to apply to input_images: canny, depth, lineart, lineart_realistic, lineart_anime, pose, pose_hands",
            required=False,
            enum=["canny", "depth", "lineart", "lineart_realistic", "lineart_anime", "pose", "pose_hands"],
        ),
    ],
)
async def call_tool(
    tool_id: Optional[str] = None,
    parameters: Optional[Dict[str, Any]] = None,
    controlnet: Optional[str] = None,
    **kwargs,
) -> str:
    # Some models wrap every arg under "parameters" so that ``tool_id`` lands
    # nested ({"parameters": {"tool_id": ..., "prompt": ..., ...}}). Lift it
    # back out before the missing-arg check below fires.
    if tool_id is None and isinstance(parameters, dict) and isinstance(parameters.get("tool_id"), str):
        tool_id = parameters.pop("tool_id")

    if tool_id is None:
        return "Error: call_tool() missing required argument: 'tool_id'"

    # Some models (e.g. GPT-5.6) flatten args to top-level instead of nesting under
    # "parameters". Recover: if parameters is missing but known fields appear in
    # kwargs, rebuild the parameters object from them.
    if parameters is None:
        _known_keys = {
            "prompt", "input_images", "input_videos", "input_audios",
            "input_media_ids", "input_video_media_ids", "input_audio_media_ids",
            "width", "height", "seed",
        }
        flat = {k: kwargs.pop(k) for k in list(kwargs) if k in _known_keys}
        if flat:
            parameters = flat
        else:
            return "Error: call_tool() missing required argument: 'parameters'"
    # Some models pass dict-valued args as JSON-encoded strings (vLLM tool-call
    # template hiccups, Claude-XML "<parameter=...>" escapes, weaker models that
    # double-encode). Try to recover by json-decoding; only error out if the
    # decoded value still isn't a dict, so the agent gets a clear next step.
    parameters = _coerce_dict_arg(parameters)
    if not isinstance(parameters, dict):
        return (
            f"Error: 'parameters' must be a JSON object, got {type(parameters).__name__}. "
            'Example: parameters={"prompt": "a golden retriever in a meadow"}'
        )
    # Route top-level controlnet param into parameters so execute_call_tool sees it
    if controlnet:
        parameters["controlnet"] = controlnet
    try:
        result = await execute_call_tool(
            tool_id=tool_id,
            parameters=parameters,
            **kwargs,
        )
    except Exception as e:
        return f"Error: {e}"

    if result.get("metadata_only"):
        # Data tool (detect-objects, ...): no media output — return the result
        # data (detections, image_size, ...) directly.
        payload = {k: v for k, v in result.items() if k not in ("metadata_only", "tool_name")}
        return json.dumps(payload)

    media_id = result["media_id"]
    workspace_filename = os.path.basename(result["path"]) if result.get("path") else None
    parts = [f"<result media_id={media_id}"]
    if workspace_filename:
        parts.append(f' workspace_file="{workspace_filename}"')
    parts.append(" />")
    parts.append(f"Not yet shown to the user. Call show(media_id={media_id}, role='final') for a committed result or role='intermediate' for inspection. ")
    parts.append(f"Use media_id {media_id} if you need to reference this output in a follow-up call_tool.")
    if workspace_filename:
        parts.append(f' For create_layout, use src="{workspace_filename}".')
    return "".join(parts)
