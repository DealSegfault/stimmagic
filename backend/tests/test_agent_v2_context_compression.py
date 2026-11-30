import json

import pytest

from agent.v2.conversation import (
    MAX_ACTIVE_VIEW_IMAGES,
    STALE_TURN_THRESHOLD,
    TRUNCATION_MIN_CHARS,
    _compress_stale_items,
)
from database import ChatItem


class _NoopSession:
    """Stand-in for AsyncSession — _compress_stale_items only awaits commit()."""

    async def commit(self):
        pass


def _user_turn():
    return ChatItem(item_type="user_message", message_text="go")


def _view_image_result(tool_call_id: str, *, view_kind: str | None = None):
    marker = {"__view_image__": True, "path": "/tmp/whatever.png", "detail": "low"}
    if view_kind:
        marker["view_kind"] = view_kind
    return ChatItem(
        item_type="tool_result",
        tool_call_id=tool_call_id,
        tool_result=json.dumps(marker),
    )


def _big_text_result(tool_call_id: str, tool_name: str = "some_tool"):
    return ChatItem(
        item_type="tool_call",
        tool_call_id=tool_call_id,
        tool_name=tool_name,
    ), ChatItem(
        item_type="tool_result",
        tool_call_id=tool_call_id,
        tool_result="x" * (TRUNCATION_MIN_CHARS + 1),
    )


def test_compaction_keeps_loaded_skills_and_counts_only_human_turns():
    from agent.v2.conversation import (
        RECENT_TURNS_TO_KEEP,
        _apply_token_budget,
        _find_user_turn_boundaries,
        _inject_last_user_context,
        _item_to_message,
    )

    skill = _item_to_message(ChatItem(
        item_type="stimpack_injection", message_text="Direct playable objectives.",
    ))
    messages = [{"role": "system", "content": "system"}]
    human_turns = []
    for i in range(12):
        turn = {"role": "user", "content": f"turn {i}: " + "x" * 4000}
        human_turns.append(turn)
        messages.extend([turn, {"role": "assistant", "content": "ok"}])
        if i == 2:
            messages.append(skill)

    assert len(_find_user_turn_boundaries(messages)) == len(human_turns)
    compacted = _apply_token_budget(messages, budget=1000)
    assert compacted.count(skill) == 1
    assert human_turns[2] not in compacted
    assert all(turn in compacted for turn in human_turns[-RECENT_TURNS_TO_KEEP:])

    # A skill loaded after the last human turn must not receive its reminders.
    compacted.append({"role": "user", "name": "_stimma_context", "content": "Camera skill."})
    _inject_last_user_context(compacted, ["current shot contract"])
    assert "current shot contract" in human_turns[-1]["content"]
    assert compacted[-1]["content"] == "Camera skill."
    assert skill["content"] == "Direct playable objectives."


@pytest.mark.asyncio
async def test_stale_view_image_result_gets_placeholdered():
    tool_call, tool_result = _big_text_result("t1")
    view_image_result = _view_image_result("t2")

    items = [tool_call, tool_result, view_image_result]
    # Push both results older than STALE_TURN_THRESHOLD user turns.
    items += [_user_turn() for _ in range(STALE_TURN_THRESHOLD + 1)]

    await _compress_stale_items(items, _NoopSession())

    assert tool_result.tool_result.startswith("[some_tool result:")
    assert view_image_result.tool_result == (
        "[Image shown earlier in this conversation — call view_image again if you need to see it]"
    )


@pytest.mark.asyncio
async def test_only_view_image_results_older_than_the_threshold_are_compressed():
    old_view_image = _view_image_result("old")
    recent_view_image = _view_image_result("recent")

    # STALE_TURN_THRESHOLD + 2 user turns: old_view_image sits before the
    # cutoff (compressed), recent_view_image sits after it (left alone).
    items = (
        [_user_turn(), old_view_image]
        + [_user_turn() for _ in range(STALE_TURN_THRESHOLD)]
        + [recent_view_image]
    )

    await _compress_stale_items(items, _NoopSession())

    assert old_view_image.tool_result == (
        "[Image shown earlier in this conversation — call view_image again if you need to see it]"
    )
    parsed = json.loads(recent_view_image.tool_result)
    assert parsed["__view_image__"] is True


@pytest.mark.asyncio
async def test_stale_video_storyboard_points_back_to_view_video():
    storyboard = _view_image_result("video", view_kind="video_storyboard")
    items = [storyboard, *[_user_turn() for _ in range(STALE_TURN_THRESHOLD + 1)]]

    await _compress_stale_items(items, _NoopSession())

    assert storyboard.tool_result == (
        "[Video storyboard shown earlier in this conversation — call view_video again if you need to inspect it]"
    )


@pytest.mark.asyncio
async def test_view_image_budget_applies_within_one_user_turn():
    images = [_view_image_result(f"image-{i}") for i in range(MAX_ACTIVE_VIEW_IMAGES + 2)]
    items = [_user_turn(), *images]

    await _compress_stale_items(items, _NoopSession())

    for image in images[:-MAX_ACTIVE_VIEW_IMAGES]:
        assert image.tool_result == (
            "[Image shown earlier in this conversation — call view_image again if you need to see it]"
        )
    for image in images[-MAX_ACTIVE_VIEW_IMAGES:]:
        assert json.loads(image.tool_result)["__view_image__"] is True


class TestToolCallArgsSanitized:
    def test_malformed_tool_args_replaced_with_valid_json(self):
        import json
        from types import SimpleNamespace
        from agent.v2.conversation import _item_to_message

        item = SimpleNamespace(
            item_type="tool_call", tool_call_id="abc", tool_name="write_file",
            tool_args='{"file_path": "x.html", "content": "<div>',  # truncated
            message_text=None, item_metadata=None,
        )
        msg = _item_to_message(item)
        args = msg["tool_calls"][0]["function"]["arguments"]
        parsed = json.loads(args)  # must not raise
        assert "_malformed_arguments" in parsed

    def test_valid_tool_args_pass_through(self):
        import json
        from types import SimpleNamespace
        from agent.v2.conversation import _item_to_message

        item = SimpleNamespace(
            item_type="tool_call", tool_call_id="abc", tool_name="write_file",
            tool_args='{"file_path": "x.html"}',
            message_text=None, item_metadata=None,
        )
        msg = _item_to_message(item)
        assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"file_path": "x.html"}


class TestSynthesizeMissingToolResults:
    @staticmethod
    def _assistant_batch(*call_ids):
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "run_code", "arguments": "{}"}}
                for cid in call_ids
            ],
        }

    @staticmethod
    def _tool_result(call_id):
        return {"role": "tool", "tool_call_id": call_id, "content": "ok"}

    def test_dangling_tool_use_gets_synthetic_result(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _synthesize_missing_tool_results,
        )

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
            {"role": "user", "content": "The user interrupted the current operation."},
        ]
        _synthesize_missing_tool_results(messages)

        assert messages[3] == {
            "role": "tool",
            "tool_call_id": "t1",
            "content": INTERRUPTED_TOOL_RESULT,
        }
        assert messages[4]["role"] == "user"

    def test_partial_batch_fills_only_missing_ids(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _synthesize_missing_tool_results,
        )

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1", "t2", "t3"),
            self._tool_result("t1"),
            {"role": "user", "content": "next"},
        ]
        _synthesize_missing_tool_results(messages)

        synthetic = [m for m in messages if m.get("content") == INTERRUPTED_TOOL_RESULT]
        assert [m["tool_call_id"] for m in synthetic] == ["t2", "t3"]
        # Inserted after the real result, before the next user message.
        assert [m.get("role") for m in messages] == ["system", "user", "assistant", "tool", "tool", "tool", "user"]

    def test_fully_answered_batch_untouched(self):
        from agent.v2.conversation import _synthesize_missing_tool_results

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
            self._tool_result("t1"),
            {"role": "assistant", "content": "done"},
        ]
        before = [dict(m) for m in messages]
        _synthesize_missing_tool_results(messages)
        assert messages == before

    def test_dangling_batch_at_end_of_conversation(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _synthesize_missing_tool_results,
        )

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
        ]
        _synthesize_missing_tool_results(messages)
        assert messages[-1]["content"] == INTERRUPTED_TOOL_RESULT


class TestOrphanedToolResults:
    """
    A server restart can persist a tool result LATE — after the user has already
    sent the next message. Nothing is missing, so a synthesize-only pass sees a
    valid history, but the stray result matches no preceding call and the
    provider 400s the whole conversation on every subsequent turn.
    """

    _assistant_batch = staticmethod(TestSynthesizeMissingToolResults._assistant_batch)
    _tool_result = staticmethod(TestSynthesizeMissingToolResults._tool_result)

    def test_late_result_after_user_message_is_dropped(self):
        from agent.v2.conversation import (
            INTERRUPTED_TOOL_RESULT,
            _repair_tool_call_pairing,
        )

        # The shape observed in the field: ask_user is called, the user answers
        # in a plain message instead, work continues, and the interrupted tool's
        # result lands much later.
        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "build the grid"},
            self._assistant_batch("ask1"),
            {"role": "user", "content": "it's a mixed model grid"},
            self._assistant_batch("bash1"),
            self._tool_result("bash1"),
            {"role": "assistant", "content": "verified"},
            self._tool_result("ask1"),          # <- lands late, orphaned
            {"role": "user", "content": "looks right"},
        ]
        _repair_tool_call_pairing(messages)

        roles = [m["role"] for m in messages]
        assert roles == [
            "system", "user", "assistant", "tool", "user",
            "assistant", "tool", "assistant", "user",
        ]
        # The orphan is gone...
        assert not any(
            m["role"] == "tool" and m["tool_call_id"] == "ask1" and m["content"] == "ok"
            for m in messages
        )
        # ...and its call is answered in place instead.
        assert messages[3] == {
            "role": "tool",
            "tool_call_id": "ask1",
            "content": INTERRUPTED_TOOL_RESULT,
        }

    def test_every_call_is_answered_and_every_result_is_claimed(self):
        """The invariant the provider actually enforces."""
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("a", "b"),
            self._tool_result("a"),
            {"role": "user", "content": "interrupted"},
            self._tool_result("b"),
            self._tool_result("ghost"),
            {"role": "assistant", "content": "done"},
        ]
        _repair_tool_call_pairing(messages)

        pending = set()
        for msg in messages:
            if msg["role"] == "tool":
                assert msg["tool_call_id"] in pending, "unclaimed tool result"
                pending.discard(msg["tool_call_id"])
                continue
            assert not pending, f"unanswered tool calls: {pending}"
            if msg["role"] == "assistant" and msg.get("tool_calls"):
                pending = {c["id"] for c in msg["tool_calls"]}
        assert not pending

    def test_result_before_any_call_is_dropped(self):
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            self._tool_result("t1"),
            {"role": "user", "content": "go"},
        ]
        _repair_tool_call_pairing(messages)
        assert [m["role"] for m in messages] == ["system", "user"]

    def test_wellformed_history_is_untouched(self):
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1", "t2"),
            self._tool_result("t1"),
            self._tool_result("t2"),
            {"role": "assistant", "content": "done"},
        ]
        before = [dict(m) for m in messages]
        _repair_tool_call_pairing(messages)
        assert messages == before

    def test_legacy_parallel_cli_results_survive_skill_injection(self):
        from agent.v2.conversation import _repair_tool_call_pairing

        skill_context = {"role": "user", "name": "_stimma_context", "content": "Skill instructions."}
        messages = [
            {"role": "user", "content": "Prepare the video."},
            self._assistant_batch("skill-a"),
            self._assistant_batch("audio-b"),
            self._tool_result("skill-a"),
            skill_context,
            {"role": "tool", "tool_call_id": "audio-b", "content": "Saved audio media 1126."},
        ]
        _repair_tool_call_pairing(messages)

        assert [call["id"] for call in messages[1]["tool_calls"]] == ["skill-a", "audio-b"]
        assert [message["tool_call_id"] for message in messages[2:4]] == ["skill-a", "audio-b"]
        assert messages[3]["content"] == "Saved audio media 1126."
        assert messages[4] == skill_context

    def test_repair_is_idempotent(self):
        from agent.v2.conversation import _repair_tool_call_pairing

        messages = [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "go"},
            self._assistant_batch("t1"),
            {"role": "user", "content": "interrupted"},
            self._tool_result("t1"),
        ]
        _repair_tool_call_pairing(messages)
        once = [dict(m) for m in messages]
        _repair_tool_call_pairing(messages)
        assert messages == once
