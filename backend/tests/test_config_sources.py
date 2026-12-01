"""Configuration contraction for external Sources and managed staging."""

import app_dirs
import pytest
import yaml
from unittest.mock import patch
from sqlalchemy import func, select

from config import (
    Settings,
    _inject_agy_cli_models,
    _inject_codex_cli_provider,
    _inject_modal_gateway_provider,
    _inject_ollama_model,
    ensure_config_exists,
    reload_settings,
)
from config_writer import remove_profile_section
from background_work_filters import media_eligible_for_background_work
from database import MediaItem
from storage_service import register_external_asset
from tests.helpers.media import create_media_item, generate_test_image


def test_installed_codex_cli_is_registered_without_api_key(monkeypatch):
    monkeypatch.delenv("STIMMA_CODEX_MODEL", raising=False)
    config_data = {}

    _inject_codex_cli_provider(config_data, "/usr/local/bin/codex")

    provider = config_data["llm_providers"][0]
    assert provider["kind"] == "codex_cli"
    assert provider["base_url"] == "codex-cli://local"
    assert "api_key" not in provider
    assert provider["models"][0]["model_id"] == "gpt-6-luna"
    assert {
        model["model_id"] for model in provider["models"]
    } == {
        "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol",
        "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
    }
    sol = next(model for model in provider["models"] if model["model_id"] == "gpt-6.1-sol")
    assert sol["name"] == "GPT-6.1 Sol · ChatGPT"
    astra = next(model for model in provider["models"] if model["model_id"] == "gpt-6-astra")
    assert astra["name"] == "GPT-6 Astra · ChatGPT"
    for model_id, name in (
        ("gpt-6.1-sol", "GPT-6.1 Sol · ChatGPT"),
        ("gpt-6-luna", "GPT-6 Luna · ChatGPT"),
    ):
        model = next(model for model in provider["models"] if model["model_id"] == model_id)
        assert model["name"] == name
        assert model["input_modalities"] == ["text", "image"]
        assert model["supports_tools"] is True
    assert "ultra" in sol["reasoning"]["levels"]
    assert provider["models"][0]["reasoning"]["levels"] == ["low", "medium", "high", "xhigh", "max"]


def test_codex_cli_registration_respects_existing_provider():
    existing = {
        "id": "codex-cli",
        "kind": "codex_cli",
        "models": [{
            "id": "codex-cli:gpt-6-luna",
            "model_id": "gpt-6-luna",
            "name": "GPT-6 Luna · ChatGPT",
            "enabled": False,
        }],
    }
    config_data = {"llm_providers": [existing]}

    _inject_codex_cli_provider(config_data, "/usr/local/bin/codex")
    _inject_codex_cli_provider(config_data, "/usr/local/bin/codex")

    assert [model["model_id"] for model in existing["models"]] == [
        "gpt-6-luna", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra",
        "gpt-6.1-sol", "gpt-6-astra", "gpt-6-sol",
    ]
    assert existing["models"][0]["enabled"] is False
    assert all(model["enabled"] for model in existing["models"][1:])



@pytest.mark.parametrize("override", ["", "gpt-5.6-sol", "gpt-5.6-luna"])
def test_codex_cli_does_not_register_retired_override(monkeypatch, override):
    monkeypatch.setenv("STIMMA_CODEX_MODEL", override)
    config_data = {}
    _inject_codex_cli_provider(config_data, "/usr/local/bin/codex")
    assert config_data["llm_providers"][0]["models"][0]["model_id"] == "gpt-6-luna"
    assert not any("gpt-5.6" in model["model_id"] for model in config_data["llm_providers"][0]["models"])


def test_codex_cli_removes_existing_retired_models():
    config_data = {"llm_providers": [{
        "id": "custom-codex", "kind": "codex_cli", "models": [
            {"id": f"custom-codex:{model}", "model_id": model}
            for model in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna")
        ],
    }]}
    _inject_codex_cli_provider(config_data, "/usr/local/bin/codex")
    assert {model["model_id"] for model in config_data["llm_providers"][0]["models"]} == {
        "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra", "gpt-6.1-sol",
        "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
    }

def test_codex_cli_registration_respects_deleted_provider():
    existing = {"kind": "codex_cli", "deleted_at": "2026-08-26T00:00:00Z"}
    config_data = {"llm_providers": [existing]}

    _inject_codex_cli_provider(config_data, "/usr/local/bin/codex")

    assert config_data["llm_providers"] == [existing]


def test_agy_cli_registration_refreshes_the_catalog():
    existing = {
        "id": "agy-cli",
        "kind": "agy_cli",
        "models": [{
            "id": "agy-cli:gemini-3.7-flash",
            "model_id": "Gemini 3.7 Flash (High)",
            "name": "Gemini 3.7 Flash · Antigravity",
        }, {
            "id": "agy-cli:gemini-3.1-pro",
            "model_id": "Gemini 3.1 Pro (High)",
        }],
    }
    config_data = {"llm_providers": [existing]}

    _inject_agy_cli_models(config_data)
    _inject_agy_cli_models(config_data)

    models = {model["id"]: model for model in existing["models"]}
    flash = models["agy-cli:gemini-3.8-flash"]
    assert flash["model_id"] == "gemini-3.8-flash-high"
    assert flash["name"] == "Gemini 3.8 Flash (High) · Antigravity"
    assert flash["model_vendor"] == "gemini"
    assert flash["reasoning"]["levels"] == ["off"]
    assert models["agy-cli:gemini-4-neon-xhigh"]["model_id"] == "gemini-4-neon-xhigh"
    assert models["agy-cli:claude-sonnet-4-6"]["model_vendor"] == "anthropic"
    assert "agy-cli:gemini-3.1-pro" not in models
    assert "agy-cli:gemini-3.7-flash" not in models
    assert len(existing["models"]) == len(models) == 23


def test_agy_cli_auto_registers_when_executable_found():
    config_data = {}
    _inject_agy_cli_models(config_data, "/usr/local/bin/agy")

    assert len(config_data["llm_providers"]) == 1
    provider = config_data["llm_providers"][0]
    assert provider["id"] == "agy-cli"
    assert provider["kind"] == "agy_cli"
    assert provider["base_url"] == "agy-cli://local"
    assert provider["enabled"] is True
    assert any(m["id"] == "agy-cli:gemini-4-hydrogen-high" for m in provider["models"])


def test_agy_cli_registration_respects_deleted_provider():
    existing = {"kind": "agy_cli", "deleted_at": "2026-08-26T00:00:00Z"}
    config_data = {"llm_providers": [existing]}

    _inject_agy_cli_models(config_data, "/usr/local/bin/agy")

    assert config_data["llm_providers"] == [existing]


def test_agy_cli_skipped_when_executable_missing():
    config_data = {}

    _inject_agy_cli_models(config_data, None)

    assert config_data == {}


def test_agy_cli_filters_catalog_to_live_agy_models():
    config_data = {
        "llm_providers": [{
            "id": "agy-cli",
            "kind": "agy_cli",
            "models": [
                {"id": "agy-cli:gemini-4-neon-high", "model_id": "gemini-4-neon-high"},
                {"id": "agy-cli:gemini-4-hydrogen-high", "model_id": "gemini-4-hydrogen-high"},
            ],
        }]
    }

    _inject_agy_cli_models(
        config_data,
        "/usr/local/bin/agy",
        available_model_ids={"gemini-4-hydrogen-high", "gemini-3.8-flash-high"},
    )

    models = config_data["llm_providers"][0]["models"]
    assert {m["id"] for m in models} == {
        "agy-cli:gemini-4-hydrogen-high",
        "agy-cli:gemini-3.8-flash",
    }


def test_ollama_is_skipped_when_binary_is_missing():
    with patch("config.shutil.which", return_value=None), patch("config.urlopen") as urlopen:
        config_data = {}
        _inject_ollama_model(config_data)

    assert config_data == {}
    urlopen.assert_not_called()


def test_ollama_is_skipped_when_server_or_model_is_unavailable():
    with patch("config.shutil.which", return_value="/usr/local/bin/ollama"), patch(
        "config.urlopen", side_effect=OSError
    ):
        config_data = {}
        _inject_ollama_model(config_data)
    assert config_data == {}

    response = type("Response", (), {
        "__enter__": lambda self: self,
        "__exit__": lambda self, *args: None,
        "read": lambda self: b'{"models": [{"name": "llama3:latest"}]}',
    })()
    with patch("config.shutil.which", return_value="/usr/local/bin/ollama"), patch(
        "config.urlopen", return_value=response
    ):
        config_data = {}
        _inject_ollama_model(config_data)
    assert config_data == {}


def test_ollama_registers_listed_model_without_starting_or_downloading_it():
    response = type("Response", (), {
        "__enter__": lambda self: self,
        "__exit__": lambda self, *args: None,
        "read": lambda self: b'{"models": [{"name": "huihui_ai/qwen3-abliterated:latest"}]}',
    })()
    with patch("config.shutil.which", return_value="/usr/local/bin/ollama"), patch(
        "config.urlopen", return_value=response
    ) as urlopen:
        config_data = {}
        _inject_ollama_model(config_data)
        _inject_ollama_model(config_data)

    provider = config_data["llm_providers"][0]
    assert provider["id"] == "ollama"
    assert [model["model_id"] for model in provider["models"]] == [
        "huihui_ai/qwen3-abliterated",
    ]
    assert urlopen.call_count == 2
    urlopen.assert_any_call("http://127.0.0.1:11434/api/tags", timeout=0.5)


def test_modal_gateway_registration_is_runtime_only_and_idempotent():
    config_data = {}

    _inject_modal_gateway_provider(config_data, "ws://127.0.0.1:8188/stp-v1")
    _inject_modal_gateway_provider(config_data, "ws://127.0.0.1:8188/stp-v1")

    assert config_data["tool_providers"] == [{
        "id": "comfyui-modal-h3",
        "name": "ComfyUI · Modal H3",
        "type": "websocket",
        "url": "ws://127.0.0.1:8188/stp-v1",
        "enabled": True,
    }]


def test_modal_gateway_registration_repairs_legacy_missing_name():
    config_data = {
        "tool_providers": [{
            "id": "comfyui-modal-h3",
            "type": "websocket",
            "url": "ws://127.0.0.1:8188/stp-v1",
            "enabled": True,
        }],
    }

    _inject_modal_gateway_provider(config_data, "ws://127.0.0.1:8188/stp-v1")

    assert config_data["tool_providers"][0]["name"] == "ComfyUI · Modal H3"


def test_legacy_destination_roles_become_hidden_migration_roots(tmp_path, monkeypatch):
    legacy_root = tmp_path / "old-output"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
profiles:
  - id: default
    name: Default
    folders:
      - path: {legacy_root}
        readonly: false
        allow_generate: true
        is_uploads_folder: true
        uploads_subfolder: uploads
    markers: []
llms: {{}}
clip:
  model: ViT-g-14
  pretrained: laion2b_s12b_b42k
face_detection:
  enabled: false
server:
  host: 127.0.0.1
  port: 8000
"""
    )

    settings = Settings.load_config(str(config_path))
    profile = settings.get_profile("default")

    assert profile is not None
    assert profile.legacy_managed_roots == [str(legacy_root)]
    assert profile.folders[0].path == str(legacy_root)
    assert "readonly" not in profile.folders[0].model_dump()
    assert "allow_generate" not in profile.folders[0].model_dump()
    assert "is_uploads_folder" not in profile.folders[0].model_dump()
    assert "uploads_subfolder" not in profile.folders[0].model_dump()

    persisted = yaml.safe_load(config_path.read_text())
    persisted_profile = persisted["profiles"][0]
    assert persisted_profile["legacy_managed_roots"] == [str(legacy_root)]
    assert persisted_profile["folders"] == [{"path": str(legacy_root)}]

    monkeypatch.setattr(app_dirs, "get_config_path", lambda: config_path)
    assert remove_profile_section("default", "legacy_managed_roots") is True
    persisted = yaml.safe_load(config_path.read_text())
    assert "legacy_managed_roots" not in persisted["profiles"][0]


def test_new_style_profile_needs_no_sources(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
profiles:
  - id: default
    name: Default
    folders: []
    markers: []
llms: {}
clip:
  model: ViT-g-14
  pretrained: laion2b_s12b_b42k
face_detection:
  enabled: false
server:
  host: 127.0.0.1
  port: 8000
"""
    )

    profile = Settings.load_config(str(config_path)).get_profile("default")

    assert profile is not None
    assert profile.folders == []
    assert profile.legacy_managed_roots == []


def test_fresh_install_config_starts_without_sources(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    cache_dir = tmp_path / "cache"
    config_path = data_dir / "config.yaml"

    monkeypatch.setattr(app_dirs, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(app_dirs, "get_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(app_dirs, "get_config_path", lambda: config_path)
    monkeypatch.setattr(
        app_dirs,
        "get_profile_dir",
        lambda profile_id=None: data_dir / "profiles" / (profile_id or "default"),
    )

    created_path = ensure_config_exists()
    profile = Settings.load_config(str(created_path)).profiles[0]

    assert created_path == config_path
    assert profile.folders == []
    assert not (tmp_path / "Documents" / "Stimma").exists()


async def test_settings_exposes_only_external_source_fields(client, tmp_path):
    before = await client.get("/api/settings")
    assert before.status_code == 200
    assert before.json()["folders"] == []

    source = tmp_path / "external-media"
    source.mkdir()
    updated = await client.patch(
        "/api/settings/folders",
        json={
            "folders": [
                {
                    "path": str(source),
                    "refresh_interval_seconds": 300,
                    "markers": [],
                }
            ]
        },
    )
    assert updated.status_code == 200

    from config import reload_settings
    reload_settings()
    response = await client.get("/api/settings")
    folder = response.json()["folders"][0]
    assert folder["path"] == str(source)
    assert "readonly" not in folder
    assert "allow_generate" not in folder
    assert "is_uploads_folder" not in folder
    assert "uploads_subfolder" not in folder


@pytest.mark.asyncio
async def test_removing_source_immediately_hides_and_deactivates_its_media(
    client, db_session, tmp_path
):
    source = tmp_path / "watched"
    retained_source = tmp_path / "still-watched"
    source_file = source / "gone-from-library.png"
    retained_file = retained_source / "still-visible.png"
    source_hash = generate_test_image(source_file)
    retained_hash = generate_test_image(retained_file)

    response = await client.patch(
        "/api/settings/folders",
        json={
            "folders": [
                {"path": str(source), "markers": []},
                {"path": str(retained_source), "markers": []},
            ]
        },
    )
    assert response.status_code == 200
    reload_settings()

    async with db_session() as session:
        removed_media = await create_media_item(
            session,
            file_path=source_file,
            file_hash=source_hash,
            file_size=source_file.stat().st_size,
            metadata_status="completed",
            clip_status="pending",
        )
        retained_media = await create_media_item(
            session,
            file_path=retained_file,
            file_hash=retained_hash,
            file_size=retained_file.stat().st_size,
            metadata_status="completed",
            clip_status="pending",
        )
        _, removed_asset = await register_external_asset(session, media=removed_media)
        _, retained_asset = await register_external_asset(session, media=retained_media)
        await session.commit()
        removed_media_id = removed_media.id
        retained_media_id = retained_media.id
        removed_asset_id = removed_asset.id
        retained_asset_id = retained_asset.id

    before = await client.get("/api/assets/browse")
    assert before.status_code == 200
    assert {item["asset_id"] for item in before.json()["items"]} >= {
        removed_asset_id,
        retained_asset_id,
    }

    response = await client.patch(
        "/api/settings/folders",
        json={"folders": [{"path": str(retained_source), "markers": []}]},
    )
    assert response.status_code == 200
    assert response.json()["deactivated_media_count"] == 1

    after = await client.get("/api/assets/browse")
    assert after.status_code == 200
    visible_ids = {item["asset_id"] for item in after.json()["items"]}
    assert removed_asset_id not in visible_ids
    assert retained_asset_id in visible_ids

    async with db_session() as session:
        removed = await session.get(MediaItem, removed_media_id)
        retained = await session.get(MediaItem, retained_media_id)
        assert removed is not None
        assert removed.file_unavailable is True
        assert retained.file_unavailable is False
        eligible_count = await session.scalar(
            select(func.count(MediaItem.id)).where(
                MediaItem.id.in_([removed_media_id, retained_media_id]),
                media_eligible_for_background_work(),
            )
        )
        assert eligible_count == 1


@pytest.mark.parametrize(("old", "current"), [
    ("codex-cli:gpt-5.6-sol", "codex-cli:gpt-6.1-sol"),
    ("codex-cli:gpt-5.6-terra", "codex-cli:gpt-6.1-sol"),
    ("codex-cli:gpt-5.6-luna", "codex-cli:gpt-6-luna"),
    ("agy-cli:gemini-3.1-pro", "agy-cli:gemini-4-neon-high"),
    ("agy-cli:gemini-3.7-flash", "agy-cli:gemini-3.8-flash"),
])
def test_retired_cli_selection_uses_current_model(old, current):
    from llm_resolver import normalize_model_slug
    assert normalize_model_slug(old) == current


def test_agy_removes_old_flash_when_replacement_already_exists():
    provider = {"id": "custom-agy", "kind": "agy_cli", "models": [
        {"id": "custom-agy:gemini-3.7-flash", "model_id": "Gemini 3.7 Flash (High)"},
        {"id": "custom-agy:gemini-3.8-flash", "model_id": "Gemini 3.8 Flash (High)", "enabled": False},
    ]}
    _inject_agy_cli_models({"llm_providers": [provider]})
    assert len(provider["models"]) == 23
    assert provider["models"][0]["model_id"] == "gemini-3.8-flash-high"
    assert provider["models"][0]["enabled"] is False
