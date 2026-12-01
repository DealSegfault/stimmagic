"""Dynamic public /llms.txt agent onboarding guide."""
from __future__ import annotations

import os

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from config import get_settings
from core.logging import get_logger
from database_registry import get_database_registry

log = get_logger(__name__)

router = APIRouter(tags=["docs"])

_PROVIDER_PRIORITY = {
    "comfyui-modal-h3": 0,
    "antigravity": 1,
    "modal-repaint": 2,
    "user-tools": 3,
    "builtin": 9,
}


def _resolve_base_url(request: Request) -> str:
    """Resolve the public base URL from forwarded headers or the request URL."""
    proto = (
        request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        or request.url.scheme
        or "http"
    )
    host = (
        request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        or request.headers.get("host", "").strip()
        or request.url.netloc
    )
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _ws_base_url(base_url: str) -> str:
    if base_url.startswith("https://"):
        return "wss://" + base_url[len("https://"):]
    if base_url.startswith("http://"):
        return "ws://" + base_url[len("http://"):]
    return base_url


def _collect_profiles() -> list[dict]:
    """Return non-sensitive profile metadata (id, name, has_pin)."""
    try:
        profiles = get_database_registry().list_profiles()
        if profiles:
            return [
                {
                    "id": p.get("id", ""),
                    "name": p.get("name", p.get("id", "")),
                    "has_pin": bool(p.get("has_pin", False)),
                }
                for p in profiles
                if p.get("id")
            ]
    except Exception as exc:  # noqa: BLE001
        log.debug("llms.txt registry profile lookup failed", error=str(exc))

    try:
        settings = get_settings()
        return [
            {
                "id": p.id,
                "name": p.name,
                "has_pin": bool(getattr(p, "pin_hash", None)),
            }
            for p in getattr(settings, "profiles", []) or []
            if getattr(p, "id", None)
        ]
    except Exception as exc:  # noqa: BLE001
        log.debug("llms.txt settings profile lookup failed", error=str(exc))
        return []


async def _collect_llm_info() -> tuple[str | None, list[dict]]:
    """Return resolved `auto` chat slug and active provider/model summaries."""
    resolved_auto: str | None = None
    try:
        from llm_resolver import resolve_auto_slug

        resolved_auto = await resolve_auto_slug("chat")
    except Exception as exc:  # noqa: BLE001
        log.debug("llms.txt auto model resolution failed", error=str(exc))

    providers_summary: list[dict] = []
    try:
        settings = get_settings()
        for provider in getattr(settings, "llm_providers", []) or []:
            if (
                getattr(provider, "deleted_at", None)
                or not getattr(provider, "enabled", True)
                or getattr(provider, "last_test_passed", None) is False
            ):
                continue
            enabled_models = [
                {
                    "id": m.id,
                    "name": m.name or m.model_id,
                }
                for m in (getattr(provider, "models", []) or [])
                if getattr(m, "enabled", True)
            ]
            if enabled_models:
                providers_summary.append({
                    "id": provider.id,
                    "name": provider.name,
                    "kind": provider.kind,
                    "models": enabled_models,
                })
    except Exception as exc:  # noqa: BLE001
        log.debug("llms.txt llm_providers lookup failed", error=str(exc))

    return resolved_auto, providers_summary


_VANILLA_H3_IDS = frozenset({"minimax-h3-t2v", "minimax-h3-i2v", "minimax-h3-r2v"})


async def _collect_tools() -> list[dict]:
    """Return live registered tools ordered with generation providers first."""
    tools_out: list[dict] = []
    repaint_configured = bool(
        os.environ.get("REPAINT_MODAL_URL", "").strip()
        or os.environ.get("STIMMA_REPAINT_BRIDGE_URL", "").strip()
    )
    try:
        from providers import ProviderRegistry

        registry = ProviderRegistry.get_instance()
        for provider_id, provider in getattr(registry, "_providers", {}).items():
            if provider_id == "modal-repaint" and not repaint_configured:
                continue
            try:
                tools = await provider.list_tools()
            except Exception as exc:  # noqa: BLE001
                log.debug("llms.txt provider.list_tools failed", provider_id=provider_id, error=str(exc))
                continue
            for tool in tools or []:
                tool_id = getattr(tool, "id", "")
                if not tool_id or tool_id in _VANILLA_H3_IDS:
                    continue
                task_types = list(getattr(tool, "task_types", []) or [])
                if not task_types and getattr(tool, "task_type", None):
                    task_types = [tool.task_type]
                tools_out.append({
                    "provider_id": provider_id,
                    "full_tool_id": f"{provider_id}:{tool_id}",
                    "name": getattr(tool, "name", tool_id) or tool_id,
                    "task_types": task_types,
                })
    except Exception as exc:  # noqa: BLE001
        log.debug("llms.txt tool registry lookup failed", error=str(exc))

    tools_out.sort(
        key=lambda t: (
            _PROVIDER_PRIORITY.get(t["provider_id"], 5),
            t["provider_id"],
            t["full_tool_id"],
        )
    )
    return tools_out


def _render_llms_txt(
    *,
    base_url: str,
    profiles: list[dict],
    resolved_auto: str | None,
    llm_providers: list[dict],
    tools: list[dict],
) -> str:
    default_profile = profiles[0]["id"] if profiles else "<profile_id>"
    ws_url = _ws_base_url(base_url)

    lines: list[str] = [
        "# Stimma",
        "",
        "> Local-first AI media library, generation orchestrator (STP / ComfyUI / Modal H3 / AGY), and agentic workspace REST API.",
        "",
        f"- Base URL: `{base_url}`",
        f"- Web UI: `{base_url}/stimma/home`",
        f"- OpenAPI JSON: `{base_url}/openapi.json`",
        f"- Swagger UI: `{base_url}/docs`",
        f"- This document: `{base_url}/llms.txt` (also `{base_url}/api/llms.txt`)",
        "",
        "## Authentication & Profiles",
        "",
        "All profile-scoped endpoints under `/api/*` require the `X-Profile-ID` header (or `?profile=<id>` query parameter). If a profile is PIN-protected, also send `X-Profile-PIN`.",
        "",
        "Available profiles on this instance:",
    ]

    if profiles:
        for p in profiles:
            pin_note = " (PIN required)" if p["has_pin"] else ""
            lines.append(f"- `{p['id']}` — {p['name']}{pin_note}")
    else:
        lines.append("- Query `GET /api/profiles` to discover profile IDs.")

    lines.extend([
        "",
        "## Live LLM Models",
        "",
        f"- Default `auto` model (chat): `{resolved_auto}`" if resolved_auto else "- Default `auto` model: query `GET /api/models/available`",
        "- Discover full model capabilities and reasoning levels: `GET /api/models/available`, `GET /api/models/providers`",
        "",
    ])

    if llm_providers:
        lines.append("Enabled LLM providers & models:")
        for provider in llm_providers:
            model_ids = ", ".join(f"`{m['id']}`" for m in provider["models"])
            lines.append(f"- **{provider['name']}** (`{provider['id']}`, `{provider['kind']}`): {model_ids}")
        lines.append("")

    lines.extend([
        "## Live Tools & Generation",
        "",
        "Inspect live tools and parameter schemas before submitting:",
        "- `GET /api/tools/providers/tools` — list all active tools and metadata",
        "- `GET /api/tools/provider-tool/{full_tool_id}` — inspect UI/parameter schema for a tool",
        "- `GET /api/tools/provider-tool/{full_tool_id}/raw-schema` — inspect raw JSON schema",
        "",
    ])

    if tools:
        lines.append("Active tools (`full_tool_id` — name — task types):")
        for t in tools:
            tt = ", ".join(t["task_types"]) if t["task_types"] else "utility"
            lines.append(f"- `{t['full_tool_id']}` — {t['name']} (`{tt}`)")
        lines.append("")

    lines.extend([
        "### MiniMax H3 Mode Selection Rules",
        "- **ALWAYS use MiniMax H3 Turbo 8-step (`steps: 8`) — NEVER use vanilla MiniMax H3.**",
        "- **0 reference images** (text only) -> `text-to-video` (`comfyui-modal-h3:minimax-h3-t2v-turbo`, `steps: 8`)",
        "- **1 reference image as fixed starting frame (00:00 lock)** -> `image-to-video` (`comfyui-modal-h3:minimax-h3-i2v-turbo`, `steps: 8`) with `input_images=[media_id]`",
        "- **>= 2 reference images (or 1 semantic identity/style anchor without locking frame 0)** -> `reference-to-video` (`comfyui-modal-h3:minimax-h3-r2v-turbo`, `steps: 8`) with `input_images=[id1, id2, ...]` mapped in order to `<Picture 1>`, `<Picture 2>`, ...",
        "- NEVER use `image-to-video` when >= 2 references are active.",
        "",
        "## Core REST Endpoints",
        "",
        "### Discovery",
        "- `GET /api/profiles` — list profiles (no `X-Profile-ID` needed)",
        "- `GET /api/models/available` — available LLM slugs, defaults, and readiness",
        "- `GET /api/tools/providers` — connected tool providers and queue capacity",
        "- `GET /api/tools/providers/tools` — active tool descriptors",
        "- `GET /api/tools/provider-tool/{full_tool_id}` — parameter schema for a tool",
        "- `GET /api/generate/folder` — default output `folder_path` for generation jobs",
        "",
        "### Reference Uploads",
        "- `POST /api/generate/upload-reference` — `multipart/form-data` (`file`, `materialize_asset=true`) -> returns `media_id` / `asset_id` / `path`",
        "- `POST /api/generate/upload-reference-video` — upload reference video",
        "- `POST /api/generate/upload-reference-audio` — upload reference audio",
        "",
        "### Async Generation Queue",
        "- `POST /api/generate/submit` — body: `{\"tool_id\": \"<full_tool_id>\", \"task_type\": \"<task_type>\", \"folder_path\": \"<folder>\", \"parameters\": {...}}` -> returns `job_id`",
        "- `GET /api/generate/jobs` — list generation jobs",
        "- `GET /api/generate/jobs/{job_id}` — poll job status (`queued` -> `processing` -> `completed` / `failed`), `result_media_id`, `result_file_path`",
        "- `DELETE /api/generate/jobs/{job_id}` — cancel/delete job",
        "",
        "### Sync Tool Execution",
        "- `POST /api/tools/execute/{full_tool_id}` — execute a utility/provider tool directly",
        "",
        "### Media & Library",
        "- `GET /api/assets/browse` — browse library assets",
        "- `GET /api/media` — list media items",
        "- `GET /api/media/{media_id}` — inspect media metadata and lineage",
        "- `GET /api/media/{media_id}/file` — download raw image/video/audio file",
        "- `GET /api/media/{media_id}/thumbnail` — thumbnail preview",
        "- `GET /api/search?q=...` — semantic/text search",
        "",
        "### Chat Agent & Flows",
        "- `GET /api/chats` / `POST /api/chats` — list or create agent chats",
        "- `GET /api/chats/{chat_id}/items` / `POST /api/chats/{chat_id}/items` — send user message (`{\"item_type\": \"user_message\", \"message_text\": \"...\"}`)",
        "- `GET /api/chats/{chat_id}/traces` — inspect agent run traces",
        "- `POST /api/chats/{chat_id}/stop` — stop active agent run",
        "- `GET /api/flows` / `POST /api/flows` / `POST /api/flows/{flow_id}/start` — repeatable visual flows",
        f"- WebSocket realtime events: `{ws_url}/ws`",
        "",
        "## Quickstart (curl)",
        "",
        "```bash",
        "# 1. Discover profiles & tools",
        f"curl -sS {base_url}/api/profiles",
        f"curl -sS -H 'X-Profile-ID: {default_profile}' {base_url}/api/tools/providers/tools",
        f"curl -sS -H 'X-Profile-ID: {default_profile}' {base_url}/api/models/available",
        "",
        "# 2. Upload a reference image (returns media_id)",
        f"curl -sS -H 'X-Profile-ID: {default_profile}' \\",
        f"  -F 'file=@reference.png' -F 'materialize_asset=true' \\",
        f"  {base_url}/api/generate/upload-reference",
        "",
        "# 3. Submit a generation job (fetch folder_path first via GET /api/generate/folder)",
        f"curl -sS -X POST -H 'X-Profile-ID: {default_profile}' -H 'Content-Type: application/json' \\",
        "  -d '{\"tool_id\":\"comfyui-modal-h3:minimax-h3-t2v-turbo\",\"task_type\":\"text-to-video\",\"folder_path\":\"/tmp\",\"parameters\":{\"prompt\":\"Wide cinematic shot at dawn.\",\"steps\":8}}' \\",
        f"  {base_url}/api/generate/submit",
        "",
        "# 4. Poll job & download output media",
        f"curl -sS -H 'X-Profile-ID: {default_profile}' {base_url}/api/generate/jobs/<job_id>",
        f"curl -sS -H 'X-Profile-ID: {default_profile}' -o out.mp4 {base_url}/api/media/<result_media_id>/file",
        "```",
        "",
    ])

    return "\n".join(lines)


@router.get("/llms.txt", include_in_schema=True)
@router.get("/api/llms.txt", include_in_schema=True)
async def get_llms_txt(request: Request) -> PlainTextResponse:
    """Return live machine-readable agent onboarding documentation."""
    base_url = _resolve_base_url(request)
    profiles = _collect_profiles()
    resolved_auto, llm_providers = await _collect_llm_info()
    tools = await _collect_tools()
    body = _render_llms_txt(
        base_url=base_url,
        profiles=profiles,
        resolved_auto=resolved_auto,
        llm_providers=llm_providers,
        tools=tools,
    )
    return PlainTextResponse(body, media_type="text/markdown")
