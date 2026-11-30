import json
from types import SimpleNamespace

import pytest

from agy_cli import (
    AgyCLICompletion,
    AgyCLIError,
    AgyCLIToolCall,
    _output_schema,
    _parse_completion,
    _planner_prompt,
    complete_with_agy_cli,
)
from config import LLMEndpointConfig
from llm import FinishReason, llm_completion


def test_output_schema_restricts_tool_names():
    schema = _output_schema(["lookup_weather", "finish"])
    name_schema = schema["properties"]["tool_calls"]["items"]["properties"]["name"]
    assert name_schema["enum"] == ["finish", "lookup_weather"]


def test_planner_prompt_contains_history_and_tools_without_inline_binary():
    prompt = _planner_prompt(
        [{"role": "user", "content": "data:image/png;base64," + "a" * 5000}],
        [{"type": "function", "function": {"name": "generate", "parameters": {}}}],
    )
    assert "inline binary asset omitted" in prompt
    assert '"name":"generate"' in prompt
    assert "a" * 5000 not in prompt


def test_planner_archives_large_observation_and_keeps_latest_context(tmp_path):
    observation = "Audio analysis start\n" + "🎵" * 58_000 + "\nAudio media IDs 1114–1126."
    messages = [
        {"role": "system", "content": "Keep the user's saved video plan."},
        {"role": "user", "content": "Resume the 141.5s film."},
        {"role": "tool", "tool_call_id": "audio", "content": observation},
        {"role": "tool", "tool_call_id": "plan", "content": "13 audio assets bound; next: eight visuals."},
    ]
    tools = [{"type": "function", "function": {"name": "run_code"}}]

    prompt = _planner_prompt(messages, tools, tmp_path)

    assert len(prompt.encode("utf-8")) <= 185_000
    tool_block, conversation = prompt.split("\nCONVERSATION_JSON:\n", 1)
    assert json.loads(tool_block.split("\nSTIMMA_TOOLS_JSON:\n", 1)[1]) == tools
    packed = json.loads(conversation)
    assert packed[:2] == messages[:2]
    assert packed[-1] == messages[-1]
    assert packed[2]["tool_call_id"] == "audio"
    assert packed[2]["content"].endswith("Audio media IDs 1114–1126.")
    [archive] = (tmp_path / ".stimma" / "agy-context").glob("*.txt")
    assert archive.read_text(encoding="utf-8") == observation
    assert archive.relative_to(tmp_path).as_posix() in packed[2]["content"]
    assert messages[2]["content"] == observation


def test_planner_rolls_up_many_small_batches_without_losing_latest_result(tmp_path):
    system = {"role": "system", "content": "Keep the saved plan and reuse generated media."}
    brief = {"role": "user", "content": "Prepare the 141.5-second edit."}
    latest = {"role": "user", "content": "Review Cave Mouth and resume the plan."}
    messages = [system, brief]
    for i in range(110):
        call_id = f"call-{i}"
        messages += [
            {"role": "assistant", "tool_calls": [{"id": call_id, "type": "function",
             "function": {"name": "run_code", "arguments": json.dumps({"code": "É" * 155})}}]},
            {"role": "tool", "tool_call_id": call_id, "content": (
                '<result media_id=1129 workspace_file="char_tribe.png" />' if i == 0 else
                "Detailed audio beat observations. " * 53
            )},
        ]
    messages += [
        latest,
        {"role": "assistant", "tool_calls": [{"id": "cave", "type": "function",
         "function": {"name": "antigravity_image", "arguments": '{"output_name":"cave.png"}'}}]},
        {"role": "tool", "tool_call_id": "cave", "content": '<result media_id=1130 workspace_file="cave.png" />'},
    ]
    tools = [{"type": "function", "function": {"name": "run_code"}},
             {"type": "function", "function": {"name": "antigravity_image"}}]
    assert all(len(json.dumps(message, ensure_ascii=False).encode("utf-8")) < 4096 for message in messages)

    prompt = _planner_prompt(messages, tools, tmp_path)
    tool_block, conversation = prompt.split("\nCONVERSATION_JSON:\n", 1)
    packed = json.loads(conversation)
    [archive] = (tmp_path / ".stimma" / "agy-context").glob("*.txt")
    omitted = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]

    assert len(prompt.encode("utf-8")) <= 185_000
    assert json.loads(tool_block.split("\nSTIMMA_TOOLS_JSON:\n", 1)[1]) == tools
    assert packed[:2] == [system, brief]
    assert packed[-3:] == messages[-3:]
    assert "1129 (char_tribe.png)" in packed[2]["content"]
    assert archive.relative_to(tmp_path).as_posix() in packed[2]["content"]
    for group in (omitted, packed):
        calls = [call["id"] for message in group for call in message.get("tool_calls", [])]
        results = [message["tool_call_id"] for message in group if message["role"] == "tool"]
        assert calls == results


def test_planner_reports_when_mandatory_instructions_alone_exceed_budget():
    messages = [{"role": "user", "content": "À" * 100_000}]

    with pytest.raises(AgyCLIError, match="latest request need .* bytes .* available after tool schemas"):
        _planner_prompt(messages, [])


def test_parse_completion_normalizes_arguments():
    result = _parse_completion({
        "status": "SUCCESS",
        "structured_output": {
            "content": "",
            "tool_calls": [{
                "id": "call_1",
                "name": "lookup_weather",
                "arguments_json": '{"city": "Paris"}',
            }],
            "finish_reason": "tool_calls",
        },
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "thinking_tokens": 10,
        },
    }, {"lookup_weather"})
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].name == "lookup_weather"
    assert result.tool_calls[0].arguments == '{"city":"Paris"}'
    assert result.prompt_tokens == 100
    assert result.completion_tokens == 20
    assert result.reasoning_tokens == 10


def test_parse_completion_handles_dict_arguments():
    result = _parse_completion({
        "status": "SUCCESS",
        "structured_output": {
            "content": "Done",
            "tool_calls": [{
                "id": "call_1",
                "name": "lookup_weather",
                "arguments_json": {"city": "Tokyo"},
            }],
            "finish_reason": "tool_calls",
        },
    }, {"lookup_weather"})
    assert result.tool_calls[0].arguments == '{"city":"Tokyo"}'


def test_parse_completion_rejects_unknown_tool():
    with pytest.raises(AgyCLIError, match="unknown Stimma tool"):
        _parse_completion({
            "status": "SUCCESS",
            "structured_output": {
                "content": "",
                "tool_calls": [{
                    "id": "call_1",
                    "name": "not_real",
                    "arguments_json": "{}",
                }],
                "finish_reason": "tool_calls",
            },
        }, {"lookup_weather"})


@pytest.mark.asyncio
async def test_llm_completion_routes_agy_provider_through_cli(monkeypatch):
    async def fake_complete(**kwargs):
        assert kwargs["model"] == "Gemini 3.1 Pro (High)"
        assert kwargs["reasoning_level"] == "high"
        assert kwargs["working_directory"] is None
        return AgyCLICompletion(
            tool_calls=[AgyCLIToolCall(
                id="call_1",
                name="lookup_weather",
                arguments='{"city":"Paris"}',
            )],
            prompt_tokens=15,
            completion_tokens=5,
            reasoning_tokens=3,
        )

    monkeypatch.setattr("agy_cli.complete_with_agy_cli", fake_complete)
    response = await llm_completion(
        LLMEndpointConfig(
            url="agy-cli://local",
            model="Gemini 3.1 Pro (High)",
            provider_kind="agy_cli",
            reasoning_level="high",
        ),
        [{"role": "user", "content": "Weather?"}],
        tools=[{
            "type": "function",
            "function": {"name": "lookup_weather", "parameters": {}},
        }],
    )

    assert response.finish_reason == FinishReason.TOOL_CALLS
    assert response.tool_calls[0].name == "lookup_weather"
    assert response.usage.prompt_tokens == 15
    assert response.usage.completion_tokens == 5
    assert response.usage.reasoning_tokens == 3
    assert response.usage.total_tokens == 20


_AGY_START_ERROR = "failed to start conversation: backend returned an empty conversation id"


@pytest.mark.asyncio
@pytest.mark.parametrize(("diagnostics", "error"), [
    ([_AGY_START_ERROR, None], None),
    ([_AGY_START_ERROR, _AGY_START_ERROR], _AGY_START_ERROR),
    (["authentication failed"], "authentication failed"),
])
async def test_agy_retries_only_the_conversation_start_error(monkeypatch, diagnostics, error):
    commands = []
    requests = []

    async def start_process(*command, stdout, **kwargs):
        diagnostic = diagnostics[len(commands)]
        commands.append(command)

        async def communicate(request):
            requests.append(request)
            payload = (
                {"status": "ERROR", "error": diagnostic} if diagnostic else
                {"status": "SUCCESS", "structured_output": {"content": "OK", "tool_calls": [], "finish_reason": "stop"}}
            )
            stdout.write((json.dumps({"event": "result", "result": payload}) + "\n").encode())

        return SimpleNamespace(returncode=int(diagnostic is not None), communicate=communicate)

    monkeypatch.setattr("agy_cli._agy_executable", lambda: "agy")
    monkeypatch.setattr("agy_cli.asyncio.create_subprocess_exec", start_process)
    kwargs = {"model": "gemini-4-neon-xhigh", "messages": [{"role": "user", "content": "OK?"}]}

    if error:
        with pytest.raises(AgyCLIError, match=error):
            await complete_with_agy_cli(**kwargs)
    else:
        result = await complete_with_agy_cli(**kwargs)
        assert result.content == "OK"
    assert len(commands) == len(diagnostics)
    assert commands == [commands[0]] * len(diagnostics)
    assert requests == [requests[0]] * len(diagnostics)
    assert commands[0][-2:] == ("--model", "gemini-4-neon-xhigh")


@pytest.mark.asyncio
@pytest.mark.parametrize("finished_reason", [None, "print_timeout"])
async def test_agy_stream_preserves_large_history_and_tool_schema(monkeypatch, finished_reason):
    messages = [
        {"role": "tool", "content": "é" * 77_000},
        {"role": "user", "content": "Resume from audio media 1126."},
    ]
    tools = [{"type": "function", "function": {"name": "read_video_plan", "parameters": {"type": "object"}}}]

    async def start_process(*command, stdout, **kwargs):
        assert command[1:7] == ("-p", "", "--input-format", "stream-json", "--output-format", "stream-json")
        assert max(len(arg.encode()) for arg in command) < 4096

        async def communicate(request):
            assert len(request) > 150_000
            event = json.loads(request)
            assert event["event"] == "user"
            prompt = event["message"]["content"][0]["text"]
            tool_block, conversation = prompt.split("\nCONVERSATION_JSON:\n", 1)
            assert json.loads(tool_block.split("\nSTIMMA_TOOLS_JSON:\n", 1)[1]) == tools
            assert json.loads(conversation) == messages
            result = {
                "status": "SUCCESS",
                "finished_reason": finished_reason,
                "structured_output": {"tool_calls": [{"name": "read_video_plan", "arguments_json": "{}"}]},
            }
            for event in ({"event": "init"}, {"event": "step_update"}, {"event": "result", "result": result}):
                stdout.write((json.dumps(event) + "\n").encode())

        return SimpleNamespace(returncode=0, communicate=communicate)

    monkeypatch.setattr("agy_cli._agy_executable", lambda: "agy")
    monkeypatch.setattr("agy_cli.asyncio.create_subprocess_exec", start_process)
    if finished_reason:
        with pytest.raises(AgyCLIError, match=finished_reason):
            await complete_with_agy_cli(messages=messages, tools=tools)
    else:
        reply = await complete_with_agy_cli(messages=messages, tools=tools)
        assert [call.name for call in reply.tool_calls] == ["read_video_plan"]
