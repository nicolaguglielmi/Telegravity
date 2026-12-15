"""Pure hook logic: payload parsing, transcript tail, policy, rendering."""

import json
import os
import stat
import time

import pytest

from telegravity import hooks, paths

# Shapes captured from a live `agy` 1.5 run (paths shortened).
STOP_PAYLOAD = {
    "artifactDirectoryPath": "/u/.gemini/antigravity-cli/brain/418d",
    "continuationActive": False,
    "conversationId": "418d",
    "cwd": "/work/MyApp",
    "error": "",
    "executionNum": 0,
    "fullyIdle": True,
    "hookEventName": "Stop",
    "lastUserInput": "Fix the failing test",
    "modelName": "gemini",
    "terminationReason": "NO_TOOL_CALL",
    "transcriptPath": "/u/.gemini/antigravity-cli/brain/418d/.system_generated/logs/transcript_full.jsonl",
    "workspacePaths": ["/work/MyApp"],
}

PRE_TOOL_PAYLOAD = {
    "conversationId": "418d",
    "cwd": "/work/MyApp",
    "hookEventName": "PreToolUse",
    "lastUserInput": "run the tests",
    "stepIdx": 2,
    "toolCall": {
        "args": {
            "CommandLine": "npm test",
            "WaitMsBeforeAsync": 5000,
            "toolSummary": "Run the test suite",
        },
        "id": "call_1",
        "name": "run_command",
    },
    "transcriptPath": "/u/.gemini/antigravity/brain/x/transcript.jsonl",
    "workspacePaths": ["/work/MyApp"],
}


def _step(**kw):
    return json.dumps(kw)


def _write_transcript(tmp_path, lines):
    path = tmp_path / "transcript_full.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


# ---------------------------------------------------------------------------
# HookEvent
# ---------------------------------------------------------------------------
def test_event_from_stop_payload():
    ev = hooks.HookEvent.from_payload(STOP_PAYLOAD)
    assert ev.name == hooks.STOP
    assert ev.termination_reason == "NO_TOOL_CALL"
    assert ev.workspace_dir == "/work/MyApp"
    assert ev.workspace_label == "MyApp"
    assert ev.product == "Antigravity CLI"
    assert ev.fully_idle is True
    assert ev.can_continue


def test_event_from_pre_tool_payload():
    ev = hooks.HookEvent.from_payload(PRE_TOOL_PAYLOAD)
    assert ev.name == hooks.PRE_TOOL_USE
    assert ev.tool_name == "run_command"
    assert ev.tool_args["CommandLine"] == "npm test"
    assert ev.product == "Antigravity"


@pytest.mark.parametrize("payload", [None, [], "x", {"toolCall": "nope", "executionNum": "zz"}])
def test_event_tolerates_garbage(payload):
    ev = hooks.HookEvent.from_payload(payload)
    assert ev.tool_args == {}
    assert ev.execution_num == 0
    assert ev.workspace_label == "?"


def test_event_falls_back_to_cwd():
    ev = hooks.HookEvent.from_payload({"cwd": "/a/b/"})
    assert ev.workspace_dir == "/a/b/"
    assert ev.workspace_label == "b"


def test_cannot_continue_past_antigravity_cap():
    ev = hooks.HookEvent.from_payload({**STOP_PAYLOAD, "executionNum": hooks.MAX_CONTINUATIONS})
    assert not ev.can_continue
    limited = hooks.HookEvent.from_payload({**STOP_PAYLOAD, "terminationReason": "MAX_INVOCATIONS"})
    assert not limited.can_continue


# ---------------------------------------------------------------------------
# Transcript
# ---------------------------------------------------------------------------
def test_read_transcript_finds_last_message_and_turn_start(tmp_path):
    path = _write_transcript(
        tmp_path,
        [
            _step(type="USER_INPUT", created_at="2026-01-01T09:00:00Z", content="old"),
            _step(type="PLANNER_RESPONSE", content="old answer"),
            _step(type="USER_INPUT", created_at="2026-01-01T10:00:00Z", content="new"),
            _step(type="PLANNER_RESPONSE", tool_calls=[{"name": "run_command"}]),
            "not json",
            _step(type="PLANNER_RESPONSE", content="  Done — tests pass.  "),
            _step(type="SYSTEM_MESSAGE", content="noise"),
        ],
    )
    info = hooks.read_transcript(path)
    assert info.last_agent_message == "Done — tests pass."
    start = info.turn_started_at
    assert start == pytest.approx(1767261600.0)
    assert info.turn_seconds(now=start + 90) == pytest.approx(90)


def test_read_transcript_only_reads_the_tail(tmp_path):
    filler = [_step(type="GENERIC", content="x" * 200) for _ in range(50)]
    path = _write_transcript(
        tmp_path,
        [_step(type="USER_INPUT", created_at="2026-01-01T10:00:00Z")]
        + filler
        + [_step(type="PLANNER_RESPONSE", content="tail answer")],
    )
    info = hooks.read_transcript(path, max_bytes=2000)
    assert info.last_agent_message == "tail answer"
    assert info.turn_started_at is None  # USER_INPUT fell outside the tail
    assert info.turn_seconds() is None


def test_read_transcript_rejects_odd_paths(tmp_path):
    assert hooks.read_transcript("") == hooks.TranscriptInfo()
    assert hooks.read_transcript(str(tmp_path / "x.txt")) == hooks.TranscriptInfo()
    assert hooks.read_transcript(str(tmp_path / "missing.jsonl")) == hooks.TranscriptInfo()


def test_read_transcript_bad_timestamp(tmp_path):
    path = _write_transcript(tmp_path, [_step(type="USER_INPUT", created_at="yesterday"), "[1]"])
    assert hooks.read_transcript(path).turn_started_at is None


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------
def _ev(**over):
    return hooks.HookEvent.from_payload({**STOP_PAYLOAD, **over})


@pytest.mark.parametrize(
    "reason, turn, away, expected",
    [
        ("NO_TOOL_CALL", 5, False, False),  # short turn, you were watching
        ("NO_TOOL_CALL", 45, False, True),
        ("NO_TOOL_CALL", None, False, True),  # unknown duration → notify
        ("NO_TOOL_CALL", 5, True, True),  # away: always
        ("ERROR", 1, False, True),
        ("MAX_INVOCATIONS", 1, False, True),
        ("USER_CANCELED", 500, False, False),
        ("USER_CANCELED", 500, True, False),
    ],
)
def test_should_push_stop(reason, turn, away, expected):
    ev = _ev(terminationReason=reason)
    assert hooks.should_push_stop(ev, turn_seconds=turn, min_turn_sec=30, away=away) is expected


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def test_format_stop_waiting_with_reply_prompt():
    info = hooks.TranscriptInfo(last_agent_message="Should I also update the docs? (y/n)")
    text = hooks.format_stop(_ev(), info, awaiting_reply=True, turn_seconds=125)
    assert "is waiting for you" in text
    assert "`MyApp`" in text
    assert "2m 05s" in text
    assert "Fix the failing test" in text
    assert "update the docs? \\(y/n\\)" in text  # escaped for MarkdownV2
    assert "Reply to this message" in text


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"terminationReason": "ERROR", "error": "API error `boom`"}, "stopped on an error"),
        ({"terminationReason": "MAX_TOKEN_BUDGET_EXCEEDED"}, "hit a limit"),
        ({"terminationReason": "TERMINAL_STEP_TYPE"}, "stopped*"),
        ({"fullyIdle": False}, "Background tasks"),
        ({"executionNum": 10}, "capped at 10"),
    ],
)
def test_format_stop_variants(over, needle):
    text = hooks.format_stop(_ev(**over), hooks.TranscriptInfo(), awaiting_reply=False)
    assert needle in text


def test_format_stop_durations_and_tags():
    ev = _ev(lastUserInput="<USER_REQUEST>\nhi\n</USER_REQUEST>")
    text = hooks.format_stop(ev, hooks.TranscriptInfo(), awaiting_reply=False, turn_seconds=7300)
    assert "2h 01m" in text
    assert "USER\\_REQUEST" not in text and "_hi_" in text
    assert "12s" in hooks.format_stop(ev, hooks.TranscriptInfo(), awaiting_reply=False, turn_seconds=12)


def test_format_tool_nudge_shows_command():
    ev = hooks.HookEvent.from_payload(PRE_TOOL_PAYLOAD)
    assert ev.tool_id == "call_1"
    text = hooks.format_tool_nudge(ev, after_sec=60)
    assert "may need your approval" in text
    assert "`run_command`" in text
    assert "```\nnpm test\n```" in text
    assert "Run the test suite" in text
    assert "1m 00s ago" in text
    assert "approve it in the IDE" in text


def test_format_tool_nudge_falls_back_to_json_args():
    ev = hooks.HookEvent.from_payload(
        {"hookEventName": "PreToolUse", "toolCall": {"name": "browser_click", "args": {"Index": 3}}}
    )
    assert '{"Index": 3}' in hooks.format_tool_nudge(ev, after_sec=30)
    bare = hooks.HookEvent.from_payload({"hookEventName": "PreToolUse", "toolCall": {"args": {}}})
    assert "`?`" in hooks.format_tool_nudge(bare, after_sec=30)


def test_tool_detail_unserialisable_args():
    class Weird:
        def __repr__(self):
            return "weird"

    assert "weird" in hooks._tool_detail({"x": Weird()})


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------
def test_default_output_never_denies_pre_tool():
    assert hooks.default_output("PreToolUse") == {"decision": "ask"}
    assert hooks.default_output("Stop") == {}
    assert hooks.default_output("PostToolUse") == {}
    assert hooks.default_output("") == {}


def test_stop_output():
    assert hooks.stop_output(None) == {}
    out = hooks.stop_output("add a changelog entry")
    assert out["decision"] == "continue"
    assert "add a changelog entry" in out["reason"]


# ---------------------------------------------------------------------------
# Endpoint file
# ---------------------------------------------------------------------------
def test_endpoint_roundtrip_is_private(data_dir):
    hooks.write_endpoint(4242, "secret")
    data = hooks.read_endpoint()
    assert data == {"port": 4242, "token": "secret", "pid": os.getpid()}
    if os.name == "posix":
        mode = stat.S_IMODE(paths.HOOK_ENDPOINT.stat().st_mode)
        assert mode == 0o600


def test_read_endpoint_missing_or_bad(data_dir):
    assert hooks.read_endpoint() is None
    paths.HOOK_ENDPOINT.write_text("{not json")
    assert hooks.read_endpoint() is None
    paths.HOOK_ENDPOINT.write_text(json.dumps({"port": "80"}))
    assert hooks.read_endpoint() is None


def test_turn_seconds_uses_clock():
    info = hooks.TranscriptInfo(turn_started_at=time.time() - 10)
    assert 9 <= info.turn_seconds() <= 12
