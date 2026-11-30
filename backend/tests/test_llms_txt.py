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
                )
            ]

    fake_provider_registry = SimpleNamespace(
        _providers={"comfyui-modal-h3": _FakeProvider()}
    )

    async def fake_resolve_auto_slug(_role: str) -> str:
        return "agy-cli:gemini-4-hydrogen-high"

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
    assert "comfyui-modal-h3:minimax-h3-r2v" in body
    assert "/api/generate/submit" in body
    assert "/api/models/available" in body
    assert "/api/tools/providers/tools" in body
    assert "/api/chats" in body
