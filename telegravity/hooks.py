"""Antigravity lifecycle hooks → Telegram push.

MCP can't push: inside Antigravity it is strictly call-response, so the server
never learns that the agent finished a turn or is blocked on a permission
prompt unless the agent itself calls a tool. Antigravity's *lifecycle hooks*
(``hooks.json``) run outside MCP, at fixed points of the agent loop — so they
are how Telegravity notices "the agent needs you" without the agent's help.

This module is the pure part: it parses a hook payload, reads the tail of the
conversation transcript for the agent's last message, renders the Telegram
text, and builds the JSON the hook must print. The server side lives in
``hook_bridge.py``; the command Antigravity runs is ``hook_cli.py``.

Contract notes, verified against live ``agy`` 1.5 runs (print mode and the
interactive ACP mode):

- ``Stop`` → ``{"decision": "continue", "reason": …}`` really re-enters the
  agent loop (the reason arrives as a system message); ``{}`` lets it stop.
  At most :data:`MAX_CONTINUATIONS` continues per user turn are honoured.
- ``continuationActive`` stays ``false`` across continues; ``executionNum``
  is what counts them.
- ``PreToolUse`` → ``{}`` **denies** the tool call, so the hook must always
  print a decision. ``ask`` is neutral: already-granted commands run without
  a prompt, the rest get the usual prompt. ``allow`` (even with
  ``permissionOverrides``) does *not* skip Antigravity's own permission
  prompt — so a hook can't approve a command remotely, only notice that one
  is probably waiting (``PreToolUse`` with no ``PostToolUse`` after a while).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import paths
from .formatting import code_block, inline_code, md2, short

STOP = "Stop"
PRE_TOOL_USE = "PreToolUse"
POST_TOOL_USE = "PostToolUse"

#: Termination reasons where holding the turn open for a reply makes sense.
CONTINUABLE = frozenset({"NO_TOOL_CALL", "ERROR"})
LIMIT_REASONS = frozenset(
    {"MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"}
)
#: The user stopped it themselves, at the keyboard — nothing to tell them.
SILENT_REASONS = frozenset({"USER_CANCELED"})

#: Antigravity ignores a Stop hook's "continue" once ``executionNum`` reaches
#: this (observed: continues at executionNum 0‥9 run, the 11th Stop ends).
MAX_CONTINUATIONS = 10

_TRANSCRIPT_TAIL_BYTES = 256 * 1024
_AGENT_MSG_LIMIT = 1500
_USER_INPUT_LIMIT = 200


@dataclass(frozen=True)
class HookEvent:
    """The fields of an Antigravity hook payload Telegravity cares about."""

    name: str
    conversation_id: str = ""
    cwd: str = ""
    workspace_paths: Tuple[str, ...] = ()
    last_user_input: str = ""
    transcript_path: str = ""
    artifact_dir: str = ""
    termination_reason: str = ""
    error: str = ""
    fully_idle: bool = True
    execution_num: int = 0
    tool_name: str = ""
    tool_id: str = ""
    tool_args: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Any) -> "HookEvent":
        p = payload if isinstance(payload, dict) else {}
        tool = p.get("toolCall") if isinstance(p.get("toolCall"), dict) else {}
        args = tool.get("args") if isinstance(tool.get("args"), dict) else {}
        paths = p.get("workspacePaths")
        try:
            execution_num = int(p.get("executionNum") or 0)
        except (TypeError, ValueError):
            execution_num = 0
        return cls(
            name=str(p.get("hookEventName") or ""),
            conversation_id=str(p.get("conversationId") or ""),
            cwd=str(p.get("cwd") or ""),
            workspace_paths=tuple(str(x) for x in paths) if isinstance(paths, list) else (),
            last_user_input=str(p.get("lastUserInput") or ""),
            transcript_path=str(p.get("transcriptPath") or ""),
            artifact_dir=str(p.get("artifactDirectoryPath") or ""),
            termination_reason=str(p.get("terminationReason") or ""),
            error=str(p.get("error") or ""),
            fully_idle=p.get("fullyIdle") is not False,
            execution_num=execution_num,
            tool_name=str(tool.get("name") or ""),
            tool_id=str(tool.get("id") or ""),
            tool_args=dict(args),
        )

    @property
    def workspace_dir(self) -> str:
        if self.workspace_paths:
            return self.workspace_paths[0]
        return self.cwd

    @property
    def workspace_label(self) -> str:
        d = self.workspace_dir.rstrip("/\\")
        return Path(d).name or d or "?"

    @property
    def product(self) -> str:
        where = f"{self.transcript_path} {self.artifact_dir}"
        return "Antigravity CLI" if "antigravity-cli" in where else "Antigravity"

    @property
    def can_continue(self) -> bool:
        return (
            self.termination_reason in CONTINUABLE
            and self.execution_num < MAX_CONTINUATIONS
        )


# ---------------------------------------------------------------------------
# Endpoint file: how the hook command finds the running server
# ---------------------------------------------------------------------------
def write_endpoint(port: int, token: str) -> None:
    paths.ensure_data_dir()
    data = json.dumps({"port": port, "token": token, "pid": os.getpid()})
    tmp = paths.HOOK_ENDPOINT.with_name(paths.HOOK_ENDPOINT.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(data)
    os.replace(tmp, paths.HOOK_ENDPOINT)


def read_endpoint() -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(paths.HOOK_ENDPOINT.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("port"), int):
        return None
    return data


# ---------------------------------------------------------------------------
# Transcript
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TranscriptInfo:
    last_agent_message: str = ""
    turn_started_at: Optional[float] = None

    def turn_seconds(self, now: Optional[float] = None) -> Optional[float]:
        if self.turn_started_at is None:
            return None
        return max(0.0, (now if now is not None else time.time()) - self.turn_started_at)


def _parse_ts(raw: Any) -> Optional[float]:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_transcript(path: str, *, max_bytes: int = _TRANSCRIPT_TAIL_BYTES) -> TranscriptInfo:
    """Pull the agent's last message and the turn's start time from the tail.

    Only the last ``max_bytes`` are read — transcripts of long conversations
    run to megabytes. Anything unreadable yields an empty ``TranscriptInfo``.
    """
    if not path or not path.endswith(".jsonl"):
        return TranscriptInfo()
    p = Path(path)
    try:
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # drop the partial first line
            raw = fh.read()
    except OSError:
        return TranscriptInfo()

    message = ""
    started: Optional[float] = None
    for line in reversed(raw.decode("utf-8", errors="replace").splitlines()):
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if not isinstance(step, dict):
            continue
        kind = step.get("type")
        if not message and kind == "PLANNER_RESPONSE":
            content = step.get("content")
            if isinstance(content, str) and content.strip():
                message = content.strip()
        elif kind == "USER_INPUT":
            started = _parse_ts(step.get("created_at"))
            break  # everything after this belongs to the current turn
    return TranscriptInfo(last_agent_message=message, turn_started_at=started)


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------
def should_push_stop(
    event: HookEvent,
    *,
    turn_seconds: Optional[float],
    min_turn_sec: int,
    away: bool,
) -> bool:
    """Whether a Stop deserves a phone notification.

    Short turns that ended normally are skipped (you were most likely watching
    them); errors and limits always notify; Away mode notifies every time.
    """
    if event.termination_reason in SILENT_REASONS:
        return False
    if away:
        return True
    if event.termination_reason in ("NO_TOOL_CALL", "") and turn_seconds is not None:
        return turn_seconds >= min_turn_sec
    return True


def _fmt_duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {(s % 3600) // 60:02d}m"


def _strip_request_tags(text: str) -> str:
    return text.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "").strip()


# ---------------------------------------------------------------------------
# Rendering (MarkdownV2)
# ---------------------------------------------------------------------------
def format_stop(
    event: HookEvent,
    info: TranscriptInfo,
    *,
    awaiting_reply: bool,
    turn_seconds: Optional[float] = None,
) -> str:
    product = md2(event.product)
    reason = event.termination_reason
    if reason == "ERROR":
        head = f"❌ *{product} stopped on an error*"
    elif reason in LIMIT_REASONS:
        head = f"⚠️ *{product} hit a limit* · {inline_code(reason)}"
    elif reason in ("NO_TOOL_CALL", ""):
        head = f"🔔 *{product} is waiting for you*"
    else:
        head = f"⏹ *{product} stopped* · {inline_code(reason)}"

    meta = [f"💼 {inline_code(event.workspace_label)}"]
    if turn_seconds is not None:
        meta.append(f"⏱ {md2(_fmt_duration(turn_seconds))}")
    lines = [head, " · ".join(meta)]

    user_input = _strip_request_tags(event.last_user_input)
    if user_input:
        lines += ["", f"👤 _{md2(short(user_input, _USER_INPUT_LIMIT))}_"]
    if event.error:
        lines += ["", inline_code(short(event.error, 300))]
    if info.last_agent_message:
        lines += ["", f"🧠 {md2(short(info.last_agent_message, _AGENT_MSG_LIMIT))}"]
    if not event.fully_idle:
        lines += ["", "_Background tasks are still running\\._"]
    if awaiting_reply:
        lines += [
            "",
            "↩️ *Reply to this message* with the next instruction — the agent is "
            "holding the turn open for you\\.",
        ]
    elif reason in CONTINUABLE and event.execution_num >= MAX_CONTINUATIONS:
        lines += [
            "",
            f"_Remote replies are capped at {MAX_CONTINUATIONS} per turn by "
            "Antigravity — continue from the IDE\\._",
        ]
    return "\n".join(lines)


_TOOL_DETAIL_KEYS = (
    "CommandLine",
    "TargetFile",
    "AbsolutePath",
    "FilePath",
    "Path",
    "Url",
    "DirectoryPath",
)


def _tool_detail(args: Dict[str, Any]) -> str:
    for key in _TOOL_DETAIL_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    rest = {k: v for k, v in args.items() if k != "toolSummary"}
    if not rest:
        return ""
    try:
        return json.dumps(rest, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(rest)


def format_tool_nudge(event: HookEvent, *, after_sec: int) -> str:
    """A tool started ``after_sec`` ago and hasn't finished: likely a prompt."""
    lines = [
        f"⏳ *{md2(event.product)} may need your approval* · {inline_code(event.tool_name or '?')}",
        f"💼 {inline_code(event.workspace_label)}",
    ]
    summary = event.tool_args.get("toolSummary")
    if isinstance(summary, str) and summary.strip():
        lines += ["", f"_{md2(short(summary.strip(), 200))}_"]
    detail = _tool_detail(event.tool_args)
    if detail:
        lines += ["", code_block(short(detail, 1500))]
    lines += [
        "",
        f"_Started {md2(_fmt_duration(after_sec))} ago with no result yet — if it's "
        "waiting on a permission prompt, approve it in the IDE\\._",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Hook outputs (what the hook command prints on stdout)
# ---------------------------------------------------------------------------
def default_output(event_name: str) -> Dict[str, Any]:
    """The do-nothing answer. PreToolUse needs ``ask``: ``{}`` would deny."""
    if event_name == PRE_TOOL_USE:
        return {"decision": "ask"}
    return {}


def continue_reason(reply: str) -> str:
    return (
        "The user is away from the IDE and replied from Telegram:\n\n"
        f"{reply}\n\n"
        "Treat this as their next instruction and continue working. When you "
        "are done, or need them again, just end your turn — they will be "
        "notified on their phone."
    )


GO_ON_REPLY = "Continue with the task."


def stop_output(reply: Optional[str]) -> Dict[str, Any]:
    if reply is None:
        return {}
    return {"decision": "continue", "reason": continue_reason(reply)}
