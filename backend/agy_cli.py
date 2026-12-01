"""Local Antigravity CLI transport for Stimma's LLM abstraction.

This transport shells out to ``agy -p ...`` with structured output (--json-schema)
instead of reading credentials or calling Gemini API directly. The CLI owns Google
OAuth, refreshes it, and returns one structured next-step decision to Stimma. Stimma
keeps ownership of tool execution and its permission model.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.logging import get_logger


log = get_logger(__name__)

# AGY clips a single model-visible prompt near 192 KB, even with stdin transport.
_MAX_PROMPT_BYTES = 185_000
EMPTY_CONVERSATION_ERROR = "failed to start conversation: backend returned an empty conversation id"


class AgyCLIError(RuntimeError):
    """Raised when Antigravity CLI cannot produce a usable completion."""


@dataclass
class AgyCLIToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class AgyCLICompletion:
    content: str = ""
    tool_calls: List[AgyCLIToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0


def find_agy_executable() -> Optional[str]:
    """Return the installed Antigravity CLI without touching its credentials."""
    configured = os.environ.get("STIMMA_AGY_CLI", "").strip()
    candidates = [
        configured,
        shutil.which("agy") or "",
        shutil.which("antigravity") or "",
        str(Path.home() / ".local" / "bin" / "agy"),
        str(Path.home() / ".gemini" / "antigravity-cli" / "bin" / "agy"),
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def list_agy_models(
    executable: Optional[str] = None,
    timeout: float = 10.0,
) -> Optional[set[str]]:
    """Return the model IDs currently exposed by `agy models`, or None on failure."""
    exe = executable or find_agy_executable()
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "models"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception:  # noqa: BLE001 — catalog filtering must never block startup
        return None
    if proc.returncode != 0:
        return None
    model_ids: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        if "\t" not in line:
            continue
        model_id = line.split("\t", 1)[0].strip()
        if model_id:
            model_ids.add(model_id)
    return model_ids or None


def _agy_executable() -> str:
    executable = find_agy_executable()
    if executable:
        return executable
    raise AgyCLIError(
        "Antigravity CLI (agy) was not found. Install it or set STIMMA_AGY_CLI to its executable path."
    )


def _scrub_large_data(value: Any) -> Any:
    """Keep the planner prompt bounded when a message contains an inline asset."""
    if isinstance(value, list):
        return [_scrub_large_data(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_large_data(item) for key, item in value.items()}
    if isinstance(value, str) and len(value) > 4096 and (
        value.startswith("data:") or "base64," in value[:128]
    ):
        return "[inline binary asset omitted; use the available Stimma media tools]"
    return value


def _output_schema(tool_names: List[str]) -> Dict[str, Any]:
    name_schema: Dict[str, Any] = {"type": "string"}
    if tool_names:
        name_schema["enum"] = sorted(set(tool_names))
    return {
        "type": "object",
        "properties": {
            "content": {"type": "string"},
            "tool_calls": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "name": name_schema,
                        "arguments_json": {"type": "string"},
                    },
                    "required": ["id", "name", "arguments_json"],
                    "additionalProperties": False,
                },
            },
            "finish_reason": {
                "type": "string",
                "enum": ["stop", "tool_calls"],
            },
        },
        "required": ["content", "tool_calls", "finish_reason"],
        "additionalProperties": False,
    }


def _archive_agy_context(text: str, workdir: Path) -> Path:
    filename = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20] + ".txt"
    relative = Path(".stimma") / "agy-context" / filename
    root = workdir.resolve()
    path = root / relative
    if not path.parent.resolve().is_relative_to(root):
        raise AgyCLIError("Antigravity context archive must be inside the chat workspace.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_file():
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            staged = Path(tmp) / filename
            staged.write_text(text, encoding="utf-8")
            staged.replace(path)
    return relative


def _roll_up_agy_history(
    messages: List[Dict[str, Any]], encoded: list[str], total: int,
    budget: int, latest_user: int | None, workdir: Path | None,
) -> str:
    # Keep the call and its results together when moving a batch out of the prompt.
    batches: list[list[int]] = []
    for i, message in enumerate(messages):
        if message.get("role") == "tool" and batches and messages[batches[-1][0]].get("tool_calls"):
            batches[-1].append(i)
        else:
            batches.append([i])

    protected = {i for i, message in enumerate(messages) if message.get("role") == "system"}
    if latest_user is not None:
        protected.add(latest_user)
    first_user = next((i for i, message in enumerate(messages)
                       if message.get("role") == "user" and message.get("name") != "_stimma_context"), None)
    latest_result = next((batch for batch in reversed(batches) if messages[batch[-1]].get("role") == "tool"), None)

    def archive_order(batch: list[int]) -> tuple[int, int]:
        message = messages[batch[0]]
        if batch == latest_result:
            return 4, batch[0]
        if batch[0] == first_user:
            return 3, batch[0]
        if message.get("role") == "user":
            return (1 if message.get("name") == "_stimma_context" else 2), batch[0]
        return 0, batch[0]

    receipts = {
        media_id: filename
        for message in messages if message.get("role") == "tool" and isinstance(message.get("content"), str)
        for media_id, filename in re.findall(
            r'<result media_id=(\d+)(?: workspace_file="([^"\n]{1,128})")?', message["content"]
        )
    }
    archive_placeholder = ".stimma/agy-context/" + "0" * 20 + ".txt" if workdir is not None else ""
    receipt_text = ", ".join(f"{media_id} ({filename})" if filename else media_id
                             for media_id, filename in list(receipts.items())[-12:])

    def marker(archive: str, include_receipts: bool = True) -> str:
        note = "Earlier chat history was compacted."
        if archive:
            note += f" Use Stimma's read_file or run_code to read small slices of {archive} if needed."
        if receipt_text and include_receipts:
            note += " Recorded generated media to look up and reuse: " + receipt_text + "."
        return json.dumps({"role": "user", "name": "_stimma_context", "content": note},
                          ensure_ascii=False, separators=(",", ":"))

    reserve = len(marker(archive_placeholder).encode("utf-8")) + 1
    omitted: set[int] = set()
    for batch in sorted(batches, key=archive_order):
        if protected.intersection(batch):
            continue
        omitted.update(batch)
        total -= sum(len(encoded[i].encode("utf-8")) + 1 for i in batch)
        if total + reserve <= budget:
            break
    total = max(2, total)
    if total > budget:
        raise AgyCLIError(
            f"Antigravity's system instructions and latest request need {total:,} bytes "
            f"with {budget:,} available after tool schemas."
        )

    archived = ""
    if workdir is not None:
        original = "\n".join(json.dumps(messages[i], ensure_ascii=False, separators=(",", ":"))
                             for i in sorted(omitted))
        archived = _archive_agy_context(original, workdir).as_posix()
    summary = marker(archived)
    if total + len(summary.encode("utf-8")) + 1 > budget:
        summary = marker(archived, include_receipts=False)
    kept = [entry for i, entry in enumerate(encoded) if i not in omitted]
    if total + len(summary.encode("utf-8")) + 1 <= budget:
        kept.insert(min(omitted), summary)
    log.info("AGY archived older chat history", entries=len(omitted), history_budget_bytes=budget)
    return "[" + ",".join(kept) + "]"


def _bounded_conversation(messages: List[Dict[str, Any]], budget: int, workdir: Optional[Path]) -> str:
    encoded = [json.dumps(message, ensure_ascii=False, separators=(",", ":")) for message in messages]
    sizes = [len(entry.encode("utf-8")) for entry in encoded]
    total = sum(sizes) + max(0, len(encoded) - 1) + 2
    if total <= budget:
        return "[" + ",".join(encoded) + "]"

    latest_user = next((
        i for i in reversed(range(len(messages)))
        if messages[i].get("role") == "user" and messages[i].get("name") != "_stimma_context"
    ), None)
    priority = {"tool": 0, "assistant": 1}
    candidates = sorted(
        (i for i, message in enumerate(messages)
         if i != latest_user and message.get("role") != "system" and sizes[i] > 4_096),
        key=lambda i: (priority.get(messages[i].get("role"), 2), i),
    )
    for i in candidates:
        message = messages[i]
        content = message.get("content")
        preview = content if isinstance(content, str) and not message.get("tool_calls") else encoded[i]
        preview_bytes = preview.encode("utf-8")
        note = "[Long history entry abbreviated. Reuse any recorded results.]"
        if workdir is not None:
            relative = _archive_agy_context(preview, workdir)
            note = (f"[Full history entry: {relative.as_posix()}. Use run_code to read a small text slice "
                    "if needed. Reuse any recorded results.]")
        compact = {key: message[key] for key in ("role", "name", "tool_call_id") if key in message}
        head = preview_bytes[:900].decode("utf-8", errors="ignore")
        tail = preview_bytes[-900:].decode("utf-8", errors="ignore")
        compact["content"] = f"{head}\n{note}\n{tail}"
        if message.get("tool_calls"):
            compact["tool_calls"] = [
                {"id": call.get("id"), "type": "function",
                 "function": {"name": call.get("function", {}).get("name"), "arguments": "{}"}}
                for call in message["tool_calls"]
            ]
        replacement = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        total += len(replacement.encode("utf-8")) - sizes[i]
        encoded[i] = replacement
        if total <= budget:
            return "[" + ",".join(encoded) + "]"

    return _roll_up_agy_history(messages, encoded, total, budget, latest_user, workdir)


def _planner_prompt(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    workdir: Optional[Path] = None,
) -> str:
    # Native providers use this metadata to replay calls. AGY reads the normalized messages.
    safe_messages = _scrub_large_data([
        {key: value for key, value in message.items() if key != "_stimma_provider_state"}
        for message in messages
    ])
    safe_tools = tools or []
    prefix = (
        "You are the language-model planner inside Stimma. Work only from the "
        "conversation and tool schemas below. Do not run shell commands, browse, "
        "inspect files, edit files, or invoke external agent tools directly. Stimma itself "
        "will execute any requested tool and return its result in the next call.\n\n"
        "Return exactly one structured next step matching the supplied output "
        "schema. If a Stimma tool is required, set finish_reason to tool_calls, "
        "use its exact name, and put a valid JSON object encoded as a string in "
        "arguments_json. Otherwise answer the user in content and set "
        "finish_reason to stop. Do not invent tool results. System messages in "
        "the conversation are authoritative.\n\n"
        "STIMMA IMAGE ROUTING RULES:\n"
        "- For still image generation (photo, illustration, scene visual), the chat uses its direct image generation pipeline (Codex / Antigravity), intentionally bypassing the local Stimma ComfyUI tool store.\n"
        "- When Antigravity is authoritative, call the exact Stimma tool antigravity_image with the complete prompt and ordered reference_media_ids; it materializes the files and invokes the real agy image generation pipeline. Do not call local image-to-image adapters.\n"
        "- SOURCE FIDELITY RULES: When reference images are present, enforce Source Fidelity > Creative Reinterpretation | Edit > Recreate | Preserve > Redesign. If uncertain, preserve the source content.\n"
        "- MULTI-ZONE INPAINTING RULES: When editing with colored regions, format prompt as EDIT MAP (ZONE N — COLOR, Target, Operation, Instruction, GLOBAL LOCK). All regions outside edit zones are strictly SOURCE-LOCKED.\n"
        "- Do not report still image generation as unavailable due to missing `.stimma/tools/` adapters. Never route still images to video adapters (MiniMax H3 / Wan22 / LTX).\n"
        "- Keep CLI prompts lean and focused on the scene description or delta. For iterative modifications in the same chat, use `--continue` or `resume --last`.\n"
        "- Include the model tag in the image filename (e.g. `<name>_antigravity.png` or `<name>_codex.png`) and display title in `show` (e.g. `<Title> · Antigravity` or `<Title> · Codex ImageGen`).\n"
        "- Respond by producing the generated image directly or utilizing agent tools (`run_code`, etc.) as appropriate.\n\n"
        "STIMMA VIDEO ROUTING RULES:\n"
        "- All video generation routes to MiniMax H3 on Modal via the local ComfyUI gateway.\n"
        "- Never report video generation as unavailable. Always generate and execute the Python generation code via `run_code`.\n"
        "- Follow the authoritative `VIDEO DISPATCH MODE` reminder in the conversation:\n"
        "  * Fast mode (⚡ fast): from `stimma.tools.image_to_video` import `minimax_h3_i2v_turbo` (for 1 image or start/end frames); from `stimma.tools.reference_to_video` import `minimax_h3_r2v_turbo` (for multi-reference or semantic anchor assets); from `stimma.tools.text_to_video` import `minimax_h3_t2v_turbo` (text-only).\n"
        "  * Standard mode: from `stimma.tools.image_to_video` import `minimax_h3_i2v`; from `stimma.tools.reference_to_video` import `minimax_h3_r2v`; from `stimma.tools.text_to_video` import `minimax_h3_t2v`.\n"
        "- If the conversation contains `[Attached files ... media_id=...]`, reuse those exact media IDs in `input_images` (e.g. `input_images=[99]`).\n"
        "- For references, use matching `<Picture 1>`, `<Picture 2>`, ... tags in the prompt.\n"
        "- Use 16:9 as width=1344, height=768 and preserve an explicitly requested duration such as 4 seconds.\n"
        "- Call `stimma.show(r, role=\"final\", title=\"<Title> · MiniMax H3\")` on the result.\n\n"
        "H3 PRODUCTION QUALITY RULES:\n"
        "- For photorealistic, production-quality, or detailed environment requests, pass "
        "`steps=8`, `scheduler=\"simple\"`, `spectrum=False`, "
        "`ref_image_size=\"max\"`, and `model_precision=\"INT8 ConvRot\"`.\n"
        "- In Ref2V prompts, treat multiple views of one location as a single coherent "
        "environment, explicitly forbid collage/split-screen/reference boards, and use "
        "the six H3 sections: subject_definitions, summary, retention_analysis, "
        "detailed_description, overall_soundscape, non_diegetic_music.\n"
        "- Keep each four-second generation to one continuous shot, one camera move, "
        "and one stable end state. If the user asks for a batch, submit each named shot "
        "once and never retry a paid generation automatically.\n"
        "- Lightning must be indirect off-screen sheet lightning: a brief cool-white "
        "ambient exposure lift reflected on wet surfaces, with no visible bolt, branching "
        "shape, glowing streak, or electrical arc in frame.\n\n"
        f"STIMMA_TOOLS_JSON:\n{json.dumps(safe_tools, ensure_ascii=False, separators=(',', ':'))}\n\n"
        "CONVERSATION_JSON:\n"
    )
    return prefix + _bounded_conversation(safe_messages, _MAX_PROMPT_BYTES - len(prefix.encode("utf-8")), workdir)


def _read_stream_result(path: Path) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("event") == "result" and isinstance(event.get("result"), dict):
                result = event["result"]
    return result


def _parse_completion(raw_payload: Dict[str, Any], allowed_tools: set[str]) -> AgyCLICompletion:
    payload: Dict[str, Any]
    if "structured_output" in raw_payload and isinstance(raw_payload["structured_output"], dict):
        payload = raw_payload["structured_output"]
    elif "content" in raw_payload:
        payload = raw_payload
    elif "response" in raw_payload and isinstance(raw_payload["response"], str):
        try:
            payload = json.loads(raw_payload["response"])
        except json.JSONDecodeError:
            payload = {"content": raw_payload["response"], "tool_calls": [], "finish_reason": "stop"}
    else:
        payload = raw_payload

    content = payload.get("content")
    if content is None:
        content = ""
    elif not isinstance(content, str):
        content = str(content)

    parsed_calls: List[AgyCLIToolCall] = []
    seen_call_ids: set[str] = set()
    calls = payload.get("tool_calls") or []
    if not isinstance(calls, list):
        raise AgyCLIError("Antigravity CLI response field 'tool_calls' is not a list.")
    for call in calls:
        if not isinstance(call, dict):
            raise AgyCLIError("Antigravity CLI returned a malformed tool call.")
        name = call.get("name")
        if not isinstance(name, str) or (allowed_tools and name not in allowed_tools):
            raise AgyCLIError(f"Antigravity CLI requested unknown Stimma tool: {name!r}.")
        arguments = call.get("arguments_json")
        if arguments is None:
            decoded_arguments = {}
        elif isinstance(arguments, dict):
            decoded_arguments = arguments
        elif isinstance(arguments, str):
            try:
                decoded_arguments = json.loads(arguments)
            except json.JSONDecodeError as exc:
                if exc.msg == "Extra data":
                    try:
                        decoder = json.JSONDecoder()
                        stripped = arguments.lstrip()
                        decoded_arguments, end = decoder.raw_decode(stripped)
                        if stripped[end:].strip():
                            log.warning(
                                "Ignoring trailing text after Antigravity tool arguments",
                                tool=name,
                            )
                    except json.JSONDecodeError:
                        raise AgyCLIError(
                            f"Antigravity CLI returned invalid arguments for tool {name!r}: {exc}"
                        ) from exc
                else:
                    raise AgyCLIError(
                        f"Antigravity CLI returned invalid arguments for tool {name!r}: {exc}"
                    ) from exc
        else:
            raise AgyCLIError(f"Antigravity CLI arguments for tool {name!r} must be a JSON string or object.")

        if not isinstance(decoded_arguments, dict):
            raise AgyCLIError(f"Antigravity CLI arguments for tool {name!r} must be an object.")

        call_id = str(call.get("id") or f"call_{uuid.uuid4().hex[:12]}")
        if call_id in seen_call_ids:
            log.warning("Ignoring duplicate Antigravity tool call id", tool=name, call_id=call_id)
            continue
        seen_call_ids.add(call_id)
        parsed_calls.append(
            AgyCLIToolCall(
                id=call_id,
                name=name,
                arguments=json.dumps(decoded_arguments, ensure_ascii=False, separators=(",", ":")),
            )
        )

    completion = AgyCLICompletion(content=content, tool_calls=parsed_calls)

    usage = raw_payload.get("usage")
    if isinstance(usage, dict):
        completion.prompt_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        completion.completion_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        completion.reasoning_tokens = int(usage.get("thinking_tokens") or usage.get("reasoning_tokens") or 0)

    return completion


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()


async def complete_with_agy_cli(
    *,
    model: Optional[str] = None,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    reasoning_level: Optional[str] = None,
    working_directory: Optional[str] = None,
) -> AgyCLICompletion:
    """Run one stateless, structured Antigravity turn using authenticated AGY CLI."""
    executable = _agy_executable()
    tool_names = [
        str(tool.get("function", {}).get("name"))
        for tool in (tools or [])
        if tool.get("function", {}).get("name")
    ]
    timeout_seconds = float(os.environ.get("STIMMA_AGY_TIMEOUT_SECONDS", "300"))
    workdir = working_directory or os.environ.get("STIMMA_AGY_WORKDIR")
    prompt = _planner_prompt(messages, tools, Path(workdir).expanduser() if workdir else None)
    schema = _output_schema(tool_names)
    request = (json.dumps({
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }, ensure_ascii=False) + "\n").encode("utf-8")

    command = [
        executable,
        "-p",
        "",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--json-schema",
        json.dumps(schema, ensure_ascii=False),
        "--disable-slash-commands",
    ]
    if model:
        command.extend(["--model", model])
    if (
        reasoning_level
        and reasoning_level in {"low", "medium", "high"}
        and (not model or "(" not in model)
    ):
        command.extend(["--effort", reasoning_level])

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    with tempfile.TemporaryDirectory(prefix="stimma-agy-") as temp_dir:
        stdout_file = Path(temp_dir) / "stdout.log"
        stderr_file = Path(temp_dir) / "stderr.log"
        can_retry_start = True
        while True:
            with open(stdout_file, "wb") as out_f, open(stderr_file, "wb") as err_f:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=out_f,
                    stderr=err_f,
                )
                try:
                    await asyncio.wait_for(process.communicate(request), timeout=deadline - loop.time())
                except asyncio.CancelledError:
                    await _stop_process(process)
                    raise
                except asyncio.TimeoutError as exc:
                    await _stop_process(process)
                    raise AgyCLIError(
                        f"Antigravity CLI timed out after {timeout_seconds:.0f} seconds."
                    ) from exc

            try:
                result = _read_stream_result(stdout_file)
            except (json.JSONDecodeError, AttributeError) as exc:
                raise AgyCLIError(f"Antigravity CLI returned an invalid stream: {exc}") from exc
            finished_reason = result.get("finished_reason")
            if process.returncode == 0 and result.get("status") == "SUCCESS" and not finished_reason:
                return _parse_completion(result, set(tool_names))

            diagnostic = str(result.get("error") or finished_reason or (
                stderr_file.read_text(encoding="utf-8", errors="replace").strip()[-2000:]
            ) or "no complete result")
            # AGY can race while opening its conversation database, before a model turn starts.
            if (
                can_retry_start and loop.time() < deadline
                and EMPTY_CONVERSATION_ERROR in diagnostic
            ):
                log.warning("AGY conversation startup failed; retrying once", model=model)
                can_retry_start = False
                continue
            if process.returncode:
                raise AgyCLIError(f"Antigravity CLI exited with status {process.returncode}: {diagnostic}")
            raise AgyCLIError(f"Antigravity CLI did not complete the turn: {diagnostic}")
