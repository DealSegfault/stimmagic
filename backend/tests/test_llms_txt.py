"""Tests for public /llms.txt and /api/llms.txt onboarding endpoints."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from core.middleware import ProfileMiddleware
from routes import llms_txt


@pytest.fixture
def llms_app(monkeypatch):
    fake_registry = SimpleNamespace(
        list_profiles=lambda: [
            {
                "id": "profile-u5o0yp",
                "name": "Default",
                "database": "/secret/path/stimma_v1.db",
                "has_pin": False,
            }
        ],
        has_profile=lambda pid: pid == "profile-u5o0yp",
    )
    fake_settings = SimpleNamespace(
        profiles=[],
        llm_providers=[
            SimpleNamespace(
                id="agy-cli",
                name="Antigravity · AGY CLI",
                kind="agy_cli",
                enabled=True,
                deleted_at=None,
                last_test_passed=True,
                api_key="super-secret-key",
                models=[
                    SimpleNamespace(
                        id="agy-cli:gemini-4-hydrogen-high",
                        model_id="gemini-4-hydrogen-high",
                        name="Gemini 4 Hydrogen (High) · Antigravity",
                        enabled=True,
                    )
                ],
            )
        ],
    )

    class _FakeProvider:
        async def list_tools(self):
            return [
                SimpleNamespace(
                    id="minimax-h3-r2v",
                    name="MiniMax H3 Reference to Video",
                    task_types=["reference-to-video"],
                    task_type="reference-to-video",
                ),
                SimpleNamespace(
                    id="minimax-h3-r2v-turbo",
                    name="MiniMax H3 Reference to Video ⚡",
                    task_types=["reference-to-video"],
                    task_type="reference-to-video",
                ),
            ]

    class _FakeRepaintProvider:
        async def list_tools(self):
            return [
                SimpleNamespace(
                    id="flux-fill:inpaint-image",
                    name="FLUX.1 Fill Repaint (cloud)",
                    task_types=["inpaint-image"],
                    task_type="inpaint-image",
                )
            ]

    fake_provider_registry = SimpleNamespace(
        _providers={
            "comfyui-modal-h3": _FakeProvider(),
            "modal-repaint": _FakeRepaintProvider(),
        }
    )

    async def fake_resolve_auto_slug(_role: str) -> str:
        return "agy-cli:gemini-4-hydrogen-high"

    monkeypatch.delenv("REPAINT_MODAL_URL", raising=False)
    monkeypatch.delenv("STIMMA_REPAINT_BRIDGE_URL", raising=False)
    monkeypatch.setattr(llms_txt, "get_database_registry", lambda: fake_registry)
    monkeypatch.setattr(llms_txt, "get_settings", lambda: fake_settings)
    monkeypatch.setattr("core.middleware.get_database_registry", lambda: fake_registry)
    monkeypatch.setattr("core.middleware.get_settings", lambda: fake_settings)
    monkeypatch.setattr("llm_resolver.resolve_auto_slug", fake_resolve_auto_slug)
    monkeypatch.setattr("providers.ProviderRegistry.get_instance", lambda: fake_provider_registry)

    app = FastAPI()
    app.add_middleware(ProfileMiddleware)
    app.include_router(llms_txt.router)
    return app


@pytest.mark.asyncio
async def test_llms_txt_and_alias_are_public_and_accurate(llms_app):
    transport = ASGITransport(app=llms_app)
    headers = {
        "Host": "127.0.0.1:9191",
        "X-Forwarded-Host": "144.76.184.186:3901",
        "X-Forwarded-Proto": "http",
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9191") as client:
        root_resp = await client.get("/llms.txt", headers=headers)
        api_resp = await client.get("/api/llms.txt", headers=headers)

    assert root_resp.status_code == 200
    assert api_resp.status_code == 200
    assert "text/markdown" in root_resp.headers["content-type"]
    assert root_resp.text == api_resp.text

    body = root_resp.text
    assert body.startswith("# Stimma\n")
    assert "http://144.76.184.186:3901" in body
    assert "127.0.0.1:9191" not in body
    assert "profile-u5o0yp" in body
    assert "/secret/path/stimma_v1.db" not in body
    assert "super-secret-key" not in body
    assert "agy-cli:gemini-4-hydrogen-high" in body
    assert "comfyui-modal-h3:minimax-h3-r2v-turbo" in body
    assert "`comfyui-modal-h3:minimax-h3-r2v`" not in body
    assert "flux-fill" not in body
    assert "steps: 8" in body
    assert "/api/generate/submit" in body
    assert "/api/models/available" in body
    assert "/api/tools/providers/tools" in body
    assert "/api/chats" in body


def test_enforce_h3_turbo_8step_rewrites_vanilla_and_locks_steps():
    from routes.generation import _enforce_h3_turbo_8step

    tool_id, params = _enforce_h3_turbo_8step(
        "comfyui-modal-h3:minimax-h3-r2v", {"prompt": "test", "steps": 20}
    )
    assert tool_id == "comfyui-modal-h3:minimax-h3-r2v-turbo"
    assert params["steps"] == 8

    tool_id2, params2 = _enforce_h3_turbo_8step(
        "comfyui-modal-h3:minimax-h3-t2v-turbo", {"prompt": "test", "steps": 25}
    )
    assert tool_id2 == "comfyui-modal-h3:minimax-h3-t2v-turbo"
    assert params2["steps"] == 8


def test_jsonrpc_provider_suppresses_vanilla_h3_when_turbo_exists():
    from providers.jsonrpc import JsonRpcProvider, StdioProviderConfig

    provider = JsonRpcProvider(StdioProviderConfig(id="comfyui-modal-h3", command="noop"))
    video_params = {"type": "object", "properties": {"prompt": {"type": "string"}}}
    assets_out = {"type": "object", "properties": {"assets": {"type": "array"}}}
    rmbg_params = {"type": "object", "properties": {"input_images": {"type": "array"}}}
    raw_tools = [
        {"id": "minimax-h3-t2v", "name": "Vanilla T2V", "task_types": ["text-to-video"], "parameter_schema": video_params, "output_schema": assets_out},
        {"id": "minimax-h3-t2v-turbo", "name": "Turbo T2V", "task_types": ["text-to-video"], "parameter_schema": video_params, "output_schema": assets_out},
        {"id": "flux2-dev", "name": "Flux.2 Dev", "task_types": ["text-to-image"], "parameter_schema": video_params, "output_schema": assets_out},
        {"id": "rmbg-2.0", "name": "RMBG", "task_types": ["remove-background"], "parameter_schema": rmbg_params, "output_schema": assets_out},
    ]
    parsed = provider._parse_and_validate_tools(raw_tools)
    assert [t.id for t in parsed] == ["minimax-h3-t2v-turbo", "rmbg-2.0"]
