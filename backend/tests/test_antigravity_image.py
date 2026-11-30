import asyncio
import json

import pytest
from PIL import Image

import agent.v2.tools.antigravity_image as antigravity_module
from agent.v2.service import _generation_call_key, _is_generation_tool_call
from agent.v2.tools.antigravity_image import (
    antigravity_image,
    build_antigravity_prompt,
    normalize_generated_still,
    validate_generated_still,
)
from agent.v2.tools.run_code import run_code
from agent.v2.tools_registry import get_tool
from agent_trace_service import trace_action_for_tool


def test_validate_generated_still_requires_readable_expected_canvas(tmp_path):
    good = tmp_path / "good.png"
    Image.new("RGB", (1344, 768), "black").save(good)
    assert validate_generated_still(good, [1344, 768]) == []

    wrong_size = tmp_path / "wrong.png"
    Image.new("RGB", (1024, 576), "black").save(wrong_size)
    errors = validate_generated_still(wrong_size, [1344, 768])
    assert any("dimensions mismatch" in error for error in errors)

    unreadable = tmp_path / "broken.png"
    unreadable.write_text("not an image", encoding="utf-8")
    errors = validate_generated_still(unreadable, [1344, 768])
    assert any("not readable" in error for error in errors)


def test_normalize_generated_still_center_crops_agy_canvas(tmp_path):
    generated = tmp_path / "agy-1376.png"
    Image.new("RGB", (1376, 768), "black").save(generated)

    assert normalize_generated_still(generated, [1344, 768]) == []
    with Image.open(generated) as image:
        assert image.size == (1344, 768)


def test_build_antigravity_prompt_declares_ordered_references(tmp_path):
    prompt = build_antigravity_prompt(
        "Put the dossier on the coffee table.",
        [(161, tmp_path / "frame.png"), (49, tmp_path / "maya.png")],
        tmp_path / "plan_04_keyframe_antigravity.png",
        expected_dimensions=[1344, 768],
    )
    assert "<Picture 1> (media_id=161)" in prompt
    assert "<Picture 2> (media_id=49)" in prompt
    assert "Put the dossier on the coffee table." in prompt
    assert "exactly 1344x768 pixels" in prompt
    assert "plan_04_keyframe_antigravity.png" in prompt


def test_antigravity_image_is_registered_and_traced_as_generation():
    tool = get_tool("antigravity_image")
    assert tool.to_openai_schema()["function"]["parameters"]["properties"]["reference_media_ids"]["maxItems"] == 3
    args = json.dumps({"prompt": "edit", "reference_media_ids": [161, 49]})
    assert _is_generation_tool_call("antigravity_image", args)
    assert _generation_call_key("antigravity_image", args).startswith("antigravity_image:")

    action = trace_action_for_tool(
        "antigravity_image",
        {"prompt": "compose the opening keyframe", "reference_media_ids": [161, 49]},
    )
    assert action["kind"] == "image_generation"
    assert "Antigravity CLI" in action["label"]
    assert action["reference_media_ids"] == [161, 49]


@pytest.mark.asyncio
async def test_four_image_references_fail_before_starting_agy(monkeypatch, tmp_path):
    def unexpected_start():
        pytest.fail("Reference validation must run before AGY executable lookup")

    monkeypatch.setattr(antigravity_module, "_agy_executable", unexpected_start)
    result = await antigravity_image(
        "Generate a storyboard.", reference_media_ids=[1, 2, 3, 4],
        workspace_dir=tmp_path, session=object(),
    )
    assert result.startswith("Error preparing Antigravity image generation:")
    assert "accepts at most 3 reference images" in result


@pytest.mark.asyncio
async def test_compose_keyframe_binds_exact_returned_media_without_calling_agy_live(monkeypatch, tmp_path):
    reference = tmp_path / "reference.png"
    Image.new("RGB", (1344, 768), "black").save(reference)

    async def fake_materialize_references(session, media_ids, workspace_dir):
        assert media_ids == [1]
        return [(1, reference)]

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            output = tmp_path / "keyframe.png"
            Image.new("RGB", (1344, 768), "white").save(output)
            return b"", b""

    async def fake_create_subprocess_exec(*args, **kwargs):
        return FakeProcess()

    async def fake_save_workspace_file(**kwargs):
        return json.dumps({"media_id": 77, "filename": "keyframe.png"})

    monkeypatch.setattr(antigravity_module, "_materialize_references", fake_materialize_references)
    monkeypatch.setattr(antigravity_module, "_agy_executable", lambda: "agy")
    monkeypatch.setattr(antigravity_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(antigravity_module, "save_workspace_file", fake_save_workspace_file)

    contract = {
        "workflow": "compose_opening_keyframe_then_i2v",
        "reference_manifest": [{"media_id": 1, "role": "continuity_anchor"}],
        "allowed_reference_media_ids": [1],
        "previous_last_frame_media_id": 1,
        "requires_previous_last_frame": True,
        "expected_dimensions": [1344, 768],
    }
    session_media_ids = []
    result = await antigravity_image(
        "Compose the opening keyframe.",
        reference_media_ids=[1],
        output_name="keyframe.png",
        output_role="intermediate",
        session=object(),
        workspace_dir=tmp_path,
        session_media_ids=session_media_ids,
        _shot_contract=contract,
    )

    assert "<result media_id=77" in result
    assert contract["opening_keyframe_media_id"] == 77
    assert contract["opening_keyframe_source_media_ids"] == [1]
    assert contract["opening_keyframe_backend"] == "antigravity:generate_image"
    assert session_media_ids == [77]


@pytest.mark.asyncio
async def test_complete_image_is_ingested_when_agy_print_mode_stays_open(monkeypatch, tmp_path):
    release = asyncio.Event()

    class HangingProcess:
        returncode = None

        async def communicate(self):
            Image.new("RGB", (1344, 768), "white").save(tmp_path / "hanging.png")
            await release.wait()
            return b"image created", b""

        def terminate(self):
            self.returncode = -15
            release.set()

        def kill(self):
            self.returncode = -9
            release.set()

    async def fake_create_subprocess_exec(*args, **kwargs):
        return HangingProcess()

    async def fake_save_workspace_file(**kwargs):
        return json.dumps({"media_id": 88, "filename": "hanging.png"})

    monkeypatch.setattr(antigravity_module, "_agy_executable", lambda: "agy")
    monkeypatch.setattr(
        antigravity_module.asyncio,
        "create_subprocess_exec",
        fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        antigravity_module,
        "save_workspace_file",
        fake_save_workspace_file,
    )

    result = await antigravity_image(
        "Generate one location clean plate.",
        output_name="hanging.png",
        output_role="intermediate",
        expected_dimensions=[1344, 768],
        session=object(),
        workspace_dir=tmp_path,
    )

    assert "<result media_id=88" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("print_stays_open", [False, True])
async def test_ingests_only_the_render_from_this_agy_conversation(monkeypatch, tmp_path, print_stays_open):
    conversation = "9f9e9855-8e6a-4eed-b7a5-287089d0986b"
    brain = tmp_path / ".gemini" / "antigravity-cli" / "brain"
    foreign = brain / "8a42d9b5-05b6-430a-a34a-a430bbbf52ed"
    own = brain / conversation
    for directory in (own, foreign):
        directory.mkdir(parents=True)
    Image.new("RGB", (1376, 768), "blue").save(own / "character_1001.jpg")
    Image.new("RGB", (1376, 768), "red").save(foreign / "character_2002.jpg")
    monkeypatch.setattr(antigravity_module.Path, "home", lambda: tmp_path)
    attempts = []

    class FakeProcess:
        def __init__(self, returncode):
            self.returncode = returncode
            self.stopped = asyncio.Event()

        async def communicate(self):
            if self.returncode == 1:
                return b"", antigravity_module.EMPTY_CONVERSATION_ERROR.encode()
            if self.returncode is None:
                await self.stopped.wait()
            return b"", b"agy print timeout"

        def terminate(self):
            self.returncode = -15
            self.stopped.set()

    async def fake_start(*command, stdout, **kwargs):
        attempts.append(command)
        assert command[command.index("--output-format") + 1] == "stream-json"
        assert command[command.index("--agent") + 1] == "stimma-image"
        assert command[command.index("--model") + 1] == "gemini-4-hydrogen-high"
        assert command[command.index("--add-dir") + 1] == str(tmp_path)
        agent = (antigravity_module.Path(kwargs["cwd"]) / ".agents/agents/stimma-image/agent.md").read_text()
        assert "excludeDefaultComponents: true" in agent
        assert "tools:\n  - generate_image\n---" in agent
        if len(attempts) == 1:
            return FakeProcess(1)
        stdout.write(json.dumps({"event": "init", "conversation_id": conversation}).encode() + b"\n")
        stdout.flush()
        return FakeProcess(None if print_stays_open else 3)

    async def fake_save(**kwargs):
        with Image.open(kwargs["path"]) as saved:
            assert saved.size == (1344, 768)
            assert saved.format == "PNG"
            assert saved.getpixel((0, 0))[2] >= 250
        return json.dumps({"media_id": 89})

    monkeypatch.setattr(antigravity_module, "_agy_executable", lambda: "agy")
    monkeypatch.setattr(antigravity_module.asyncio, "create_subprocess_exec", fake_start)
    monkeypatch.setattr(antigravity_module, "save_workspace_file", fake_save)
    result = await antigravity_image(
        "Generate one reference image.", output_name="character.png",
        expected_dimensions=[1344, 768], workspace_dir=tmp_path, session=object(),
    )
    assert "<result media_id=89" in result
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_image_timeout_reports_only_the_structured_agy_error(monkeypatch, tmp_path):
    class FailedProcess:
        returncode = 3

        async def communicate(self):
            return b"", b"verbose CLI diagnostics"

    async def failed_start(*command, stdout, **kwargs):
        events = [
            {"event": "step_update", "result": "protobuf debug noise"},
            {"event": "result", "result": {"status": "ERROR", "error": "Image tool timed out"}},
        ]
        for event in events:
            stdout.write((json.dumps(event) + "\n").encode())
        stdout.flush()
        return FailedProcess()

    monkeypatch.setattr(antigravity_module, "_agy_executable", lambda: "agy")
    monkeypatch.setattr(antigravity_module.asyncio, "create_subprocess_exec", failed_start)
    with pytest.raises(antigravity_module.AntigravityImageUnresolved) as error:
        await antigravity_image("Generate one image.", session=object(), workspace_dir=tmp_path)

    assert str(error.value) == (
        "Antigravity returned no usable image for antigravity_image.png (exit 3): Image tool timed out"
    )


@pytest.mark.asyncio
async def test_compose_run_code_rejects_local_image_adapter(tmp_path):
    result = await run_code(
        "from stimma.tools.image_to_image import nano_banana_pro_edit",
        workspace_dir=tmp_path,
        session=object(),
        chat_id=1,
        _shot_contract={"workflow": "compose_opening_keyframe_then_i2v"},
    )
    assert "must use the real" in result
