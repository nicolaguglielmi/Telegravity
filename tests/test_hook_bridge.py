"""Server side of the hooks: Telegram pushes, Away-mode waits, the socket."""

import asyncio
import dataclasses
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import TelegramError
from telegravity.hook_bridge import HookBridge

from telegravity import hook_cli, hooks, paths

from .test_hooks import PRE_TOOL_PAYLOAD, STOP_PAYLOAD


@pytest.fixture
def bot():
    bot = AsyncMock()
    counter = iter(range(100, 1000))

    async def send_message(**kwargs):
        msg = MagicMock()
        msg.message_id = next(counter)
        return msg

    bot.send_message.side_effect = send_message
    return bot


@pytest.fixture
def bridge(bot, state, config):
    return HookBridge(bot, state, config)


def _stop(**over):
    return {**STOP_PAYLOAD, "transcriptPath": "", **over}


async def _until(cond, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.01)


def _sent_text(bot, i=-1):
    return bot.send_message.call_args_list[i].kwargs["text"]


# ---------------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------------
async def test_stop_pushes_and_lets_agent_stop(bridge, bot, state):
    out = await bridge.handle(_stop(), wait=600)
    assert out == {}
    assert "is waiting for you" in _sent_text(bot)
    assert bot.send_message.call_args.kwargs["reply_markup"] is None
    assert state.agent.status == "waiting"
    assert state.hook_seen_at is not None


async def test_stop_silent_when_push_off(bridge, bot, state):
    state.notify_enabled = False
    assert await bridge.handle(_stop(), wait=600) == {}
    bot.send_message.assert_not_called()


async def test_stop_skips_short_turns(bridge, bot, tmp_path):
    transcript = tmp_path / "t.jsonl"
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    transcript.write_text(json.dumps({"type": "USER_INPUT", "created_at": now}) + "\n")
    assert await bridge.handle(_stop(transcriptPath=str(transcript)), wait=0) == {}
    bot.send_message.assert_not_called()


async def test_stop_user_cancel_is_quiet(bridge, bot, state):
    assert await bridge.handle(_stop(terminationReason="USER_CANCELED")) == {}
    bot.send_message.assert_not_called()
    assert state.agent.status == "idle"


async def test_stop_error_marks_agent(bridge, bot, state):
    await bridge.handle(_stop(terminationReason="ERROR", error="boom"))
    assert state.agent.status == "error"
    assert "stopped on an error" in _sent_text(bot)


async def test_away_stop_reply_continues_agent(bridge, bot, state):
    state.away_mode = True
    task = asyncio.create_task(bridge.handle(_stop(), wait=30))
    await _until(lambda: bridge.pending() == 1)
    assert "Reply to this message" in _sent_text(bot)
    assert bridge.resolve_reply("also bump the version")
    out = await task
    assert out["decision"] == "continue"
    assert "also bump the version" in out["reason"]
    stamped = bot.edit_message_text.call_args.kwargs
    assert "Sent to the agent" in stamped["text"]
    assert stamped["reply_markup"] is None
    assert bridge.pending() == 0
    assert state.agent.status == "executing"


async def test_away_stop_buttons(bridge, bot, state):
    state.away_mode = True
    task = asyncio.create_task(bridge.handle(_stop(), wait=30))
    await _until(lambda: bridge.pending() == 1)
    token = next(iter(bridge._waiters))
    assert bridge.resolve_callback(token, "explode") is None  # not a real action
    assert bridge.resolve_callback(token, "go") == "▶️ Continuing"
    out = await task
    assert out["reason"] == hooks.continue_reason(hooks.GO_ON_REPLY)

    task = asyncio.create_task(bridge.handle(_stop(), wait=30))
    await _until(lambda: bridge.pending() == 1)
    token = next(iter(bridge._waiters))
    assert bridge.resolve_callback(token, "stop") == "⏹ Stopping"
    assert await task == {}
    assert bridge.resolve_callback(token, "stop") is None  # already gone


async def test_away_stop_times_out(bridge, bot, state):
    state.away_mode = True
    assert await bridge.handle(_stop(), wait=0) == {}  # wait 0 → no hold
    out = await asyncio.wait_for(bridge.handle(_stop(), wait=1), timeout=5)
    assert out == {}
    assert "No reply" in bot.edit_message_text.call_args.kwargs["text"]


async def test_away_stop_does_not_hold_past_cap(bridge, bot, state):
    state.away_mode = True
    out = await bridge.handle(_stop(executionNum=hooks.MAX_CONTINUATIONS), wait=30)
    assert out == {}
    assert "capped" in _sent_text(bot)


async def test_away_stop_send_failure_releases(bridge, bot, state):
    state.away_mode = True
    bot.send_message.side_effect = TelegramError("down")
    assert await bridge.handle(_stop(), wait=30) == {}
    assert bridge.pending() == 0


async def test_reply_goes_to_the_notification_it_answers(bridge, bot, state):
    state.away_mode = True
    first = asyncio.create_task(bridge.handle(_stop(conversationId="a"), wait=30))
    await _until(lambda: bridge.pending() == 1)
    second = asyncio.create_task(bridge.handle(_stop(conversationId="b"), wait=30))
    await _until(lambda: bridge.pending() == 2)
    first_msg_id = bridge._waiters[next(iter(bridge._waiters))].message_id

    assert bridge.resolve_reply("for A", first_msg_id)
    assert (await first)["reason"].count("for A") == 1
    assert not second.done()
    assert not bridge.resolve_reply("stray", reply_to_message_id=None, allow_fallback=False)
    assert bridge.resolve_reply("for B")  # falls back to the latest
    assert "for B" in (await second)["reason"]
    assert not bridge.resolve_reply("nobody waiting")


async def test_release_all_lets_everyone_go(bridge, state):
    state.away_mode = True
    a = asyncio.create_task(bridge.handle(_stop(conversationId="a"), wait=30))
    b = asyncio.create_task(bridge.handle(_stop(conversationId="b"), wait=30))
    await _until(lambda: bridge.pending() == 2)
    assert bridge.release_all() == 2
    assert await a == {} and await b == {}
    assert bridge.release_all() == 0


async def test_stamp_failure_is_harmless(bridge, bot, state):
    state.away_mode = True
    bot.edit_message_text.side_effect = TelegramError("gone")
    task = asyncio.create_task(bridge.handle(_stop(), wait=30))
    await _until(lambda: bridge.pending() == 1)
    bridge.resolve_reply("ok")
    assert (await task)["decision"] == "continue"


# ---------------------------------------------------------------------------
# Tool watchdog (PreToolUse → PostToolUse)
# ---------------------------------------------------------------------------
def _post(**over):
    return {**PRE_TOOL_PAYLOAD, "hookEventName": "PostToolUse", **over}


@pytest.fixture
def quick_nudge(bot, state, config):
    cfg = dataclasses.replace(config, approval_nudge_sec=1)
    return HookBridge(bot, state, cfg)


async def test_pre_tool_answers_ask_immediately(bridge, bot, state):
    assert await bridge.handle(PRE_TOOL_PAYLOAD, wait=600) == {"decision": "ask"}
    bot.send_message.assert_not_called()
    assert state.agent.status == "executing"
    assert state.agent.detail == "Run the test suite"
    assert bridge.watched_tools() == 1
    assert await bridge.handle(_post()) == {}
    assert bridge.watched_tools() == 0


async def test_stuck_tool_gets_a_nudge_then_a_stamp(quick_nudge, bot, state):
    b = quick_nudge
    await b.handle(PRE_TOOL_PAYLOAD)
    await _until(lambda: bot.send_message.called)
    assert "may need your approval" in _sent_text(bot)
    assert state.agent.status == "waiting"
    await b.handle(_post())
    assert "It went through" in bot.edit_message_text.call_args.kwargs["text"]
    await b.handle(_post())  # duplicate PostToolUse is a no-op


async def test_failed_tool_stamp_shows_error(quick_nudge, bot):
    b = quick_nudge
    await b.handle(PRE_TOOL_PAYLOAD)
    await _until(lambda: bot.send_message.called)
    await b.handle(_post(error="user denied permission"))
    assert "user denied permission" in bot.edit_message_text.call_args.kwargs["text"]


async def test_fast_tool_never_nudges(quick_nudge, bot):
    b = quick_nudge
    await b.handle(PRE_TOOL_PAYLOAD)
    await b.handle(_post())
    await asyncio.sleep(1.2)
    bot.send_message.assert_not_called()


async def test_nudge_respects_push_off(quick_nudge, bot, state):
    state.notify_enabled = False
    await quick_nudge.handle(PRE_TOOL_PAYLOAD)
    await asyncio.sleep(1.2)
    bot.send_message.assert_not_called()


async def test_nudge_send_failure(quick_nudge, bot):
    bot.send_message.side_effect = TelegramError("down")
    await quick_nudge.handle(PRE_TOOL_PAYLOAD)
    await asyncio.sleep(1.2)
    await quick_nudge.handle(_post())  # nothing to stamp
    bot.edit_message_text.assert_not_called()


async def test_stop_clears_the_conversations_tools(quick_nudge, bot, state):
    b = quick_nudge
    state.notify_enabled = False
    other = {**PRE_TOOL_PAYLOAD, "conversationId": "other"}
    await b.handle(PRE_TOOL_PAYLOAD)
    await b.handle(other)
    state.notify_enabled = True
    await _until(lambda: b._tools and all(w.message_id is None for w in b._tools.values()))
    # Re-arm one with a sent nudge so the Stop has something to stamp.
    await b.handle(PRE_TOOL_PAYLOAD)
    await _until(lambda: bot.send_message.called)
    await b.handle(_stop(conversationId="418d"))
    assert "Turn ended" in bot.edit_message_text.call_args_list[0].kwargs["text"]
    assert list(b._tools) == ["other:call_1"]


async def test_watchdog_disabled_and_bounded(bot, state, config):
    off = HookBridge(bot, state, dataclasses.replace(config, approval_nudge_sec=0))
    await off.handle(PRE_TOOL_PAYLOAD)
    assert off.watched_tools() == 0
    no_id = HookBridge(bot, state, config)
    await no_id.handle({**PRE_TOOL_PAYLOAD, "toolCall": {"name": "run_command"}})
    assert no_id.watched_tools() == 0

    many = HookBridge(bot, state, config)
    for i in range(70):
        await many.handle({**PRE_TOOL_PAYLOAD, "toolCall": {"id": f"c{i}", "name": "run_command"}})
    assert many.watched_tools() == 64
    await many.handle(PRE_TOOL_PAYLOAD)
    await many.handle(PRE_TOOL_PAYLOAD)  # same id re-armed, not duplicated
    assert many.watched_tools() == 64
    await many.stop()
    assert many.watched_tools() == 0


async def test_unknown_event_gets_default(bridge, bot):
    assert await bridge.handle({"hookEventName": "PreInvocation"}) == {}
    assert await bridge.handle("garbage") == {}
    bot.send_message.assert_not_called()


# ---------------------------------------------------------------------------
# Socket + endpoint, driven by the real client code
# ---------------------------------------------------------------------------
async def test_socket_roundtrip_with_client(bridge, data_dir):
    await bridge.start()
    try:
        endpoint = hooks.read_endpoint()
        assert endpoint["port"] == bridge.port
        assert endpoint["pid"] == os.getpid()
        out = await asyncio.to_thread(hook_cli.ask_server, PRE_TOOL_PAYLOAD, 5)
        assert out == {"decision": "ask"}
        out = await asyncio.to_thread(hook_cli.ask_server, _post(), 5)
        assert out == {}
    finally:
        await bridge.stop()
    assert not paths.HOOK_ENDPOINT.exists()


async def test_socket_rejects_bad_token(bridge, data_dir):
    await bridge.start()
    try:
        hooks.write_endpoint(bridge.port, "wrong-token")
        with pytest.raises(hook_cli.ServerUnavailable, match="unauthorized"):
            await asyncio.to_thread(hook_cli.ask_server, PRE_TOOL_PAYLOAD, 5)
    finally:
        await bridge.stop()
    # Endpoint no longer carries our token → left alone for its owner.
    assert paths.HOOK_ENDPOINT.exists()


async def test_socket_survives_garbage(bridge, data_dir):
    await bridge.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", bridge.port)
        writer.write(b"this is not json\n")
        await writer.drain()
        line = await reader.readline()
        assert json.loads(line) == {"output": None}
        writer.close()

        reader, writer = await asyncio.open_connection("127.0.0.1", bridge.port)
        writer.write(json.dumps({"token": bridge.token, "wait": "x", "payload": {}}).encode() + b"\n")
        await writer.drain()
        assert json.loads(await reader.readline()) == {"output": {}}
        writer.close()
    finally:
        await bridge.stop()


async def test_hook_subprocess_end_to_end(bridge, bot, state, data_dir):
    """The real `python -m telegravity hook` against a live bridge."""
    await bridge.start()
    import telegravity

    src_root = os.path.dirname(os.path.dirname(telegravity.__file__))
    env = {
        **os.environ,
        "TELEGRAVITY_DATA_DIR": str(data_dir),
        # Import this checkout, not whatever telegravity the venv has installed.
        "PYTHONPATH": src_root + os.pathsep + os.environ.get("PYTHONPATH", ""),
    }
    try:
        state.away_mode = True
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "telegravity", "hook", "--wait", "20",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        proc.stdin.write(json.dumps(_stop()).encode())
        proc.stdin.close()
        await _until(lambda: bridge.pending() == 1, timeout=10)
        bridge.resolve_reply("ship it")
        out, err = await asyncio.wait_for(proc.communicate(), timeout=10)
        assert proc.returncode == 0, err
        result = json.loads(out)
        assert result["decision"] == "continue"
        assert "ship it" in result["reason"]
    finally:
        await bridge.stop()


async def test_start_and_stop_with_dataclass_config(bot, state, config, data_dir):
    cfg = dataclasses.replace(config, notify_min_turn_sec=0)
    b = HookBridge(bot, state, cfg)
    await b.start()
    await b.stop()
    await b.stop()  # idempotent
