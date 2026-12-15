"""Server side of the Antigravity hooks: localhost socket → Telegram.

The hook command (``telegravity hook``) is a short-lived process Antigravity
starts at each lifecycle event. It can't long-poll Telegram itself — only one
process may hold ``getUpdates`` per bot token, and that's the running server.
So the server opens a tiny JSON-lines socket on ``127.0.0.1`` and publishes the
port plus a random token in ``<data dir>/hook-endpoint.json`` (mode 0600). The
hook connects, hands over the payload, and — in Away mode — waits while the
user replies on Telegram.

Wire format, one line each way::

    → {"token": "...", "wait": 600, "payload": {...hook stdin...}}
    ← {"output": {...what the hook prints...}}

What it does with the events:

- ``Stop`` → push "the agent is waiting for you" with its last message. In
  Away mode the hook is held open: a Telegram reply becomes the agent's next
  instruction (the hook answers ``continue``).
- ``PreToolUse`` / ``PostToolUse`` → a watchdog. A tool that started and
  hasn't finished after ``approval_nudge_sec`` is almost always stuck on a
  permission prompt, so the user gets a ping (hooks can't approve it — see
  ``hooks.py``). When the tool finally completes, the ping is stamped.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError

from . import hooks, paths
from .config import Config
from .formatting import md2, short
from .state import StateManager

logger = logging.getLogger(__name__)

MAX_WAIT_SEC = 3600
MAX_WATCHED_TOOLS = 64
_READ_LIMIT = 8 * 1024 * 1024  # tool args can embed whole files


@dataclass
class _Waiter:
    """A Stop hook held open until the user answers on Telegram."""

    token: str
    future: "asyncio.Future[Tuple[str, str]]"
    text: str = ""
    message_id: Optional[int] = None
    created_at: float = field(default_factory=time.monotonic)


@dataclass
class _ToolWatch:
    """A tool call between PreToolUse and PostToolUse."""

    event: hooks.HookEvent
    task: Optional["asyncio.Task[None]"] = None
    text: str = ""
    message_id: Optional[int] = None


class HookBridge:
    """Turns hook payloads into Telegram pushes and collects remote replies."""

    def __init__(self, bot: Bot, state: StateManager, config: Config):
        self.bot = bot
        self.state = state
        self.config = config
        self.token = secrets.token_urlsafe(24)
        self.port: Optional[int] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._waiters: Dict[str, _Waiter] = {}
        self._tools: Dict[str, _ToolWatch] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_conn, host="127.0.0.1", port=0, limit=_READ_LIMIT
        )
        self.port = self._server.sockets[0].getsockname()[1]
        hooks.write_endpoint(self.port, self.token)
        logger.info("Hook bridge listening on 127.0.0.1:%s", self.port)

    async def stop(self) -> None:
        self.release_all()
        for watch in self._tools.values():
            if watch.task is not None:
                watch.task.cancel()
        self._tools.clear()
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # pragma: no cover - best effort on shutdown
                pass
            self._server = None
        current = hooks.read_endpoint()
        if current and current.get("pid") == os.getpid() and current.get("token") == self.token:
            try:
                paths.HOOK_ENDPOINT.unlink()
            except OSError:  # pragma: no cover - raced with another process
                pass

    # ------------------------------------------------------------------
    # Socket
    # ------------------------------------------------------------------
    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        response: Dict[str, Any] = {"output": None}
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            request = json.loads(line or b"{}")
            token = request.get("token") if isinstance(request, dict) else None
            if not isinstance(token, str) or not hmac.compare_digest(token, self.token):
                response = {"error": "unauthorized"}
            else:
                try:
                    wait = int(request.get("wait") or 0)
                except (TypeError, ValueError):
                    wait = 0
                response = {"output": await self.handle(request.get("payload"), wait=wait)}
        except Exception:
            logger.exception("Hook request failed")
        try:
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        except Exception:  # pragma: no cover - client already gone
            pass

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------
    async def handle(self, payload: Any, *, wait: int = 0) -> Dict[str, Any]:
        event = hooks.HookEvent.from_payload(payload)
        wait = max(0, min(wait, MAX_WAIT_SEC))
        self.state.hook_seen_at = time.time()
        if event.name == hooks.STOP:
            return await self._on_stop(event, wait)
        if event.name == hooks.PRE_TOOL_USE:
            return self._on_pre_tool(event)
        if event.name == hooks.POST_TOOL_USE:
            await self._on_post_tool(event)
        return hooks.default_output(event.name)

    def _pushes_on(self) -> bool:
        return self.state.notify_enabled or self.state.away_mode

    async def _on_stop(self, event: hooks.HookEvent, wait: int) -> Dict[str, Any]:
        await self._forget_tools(event.conversation_id, "⏹ _Turn ended\\._")
        info = await asyncio.to_thread(hooks.read_transcript, event.transcript_path)
        turn = info.turn_seconds()
        reason = event.termination_reason
        if reason in hooks.SILENT_REASONS:
            self.state.update_agent("idle", "stopped by you")
        elif reason in ("NO_TOOL_CALL", ""):
            self.state.update_agent("waiting", f"{event.workspace_label}: turn finished")
        else:
            self.state.update_agent("error", f"{event.workspace_label}: {reason.lower()}")

        away = self.state.away_mode
        if not self._pushes_on():
            return {}
        if not hooks.should_push_stop(
            event, turn_seconds=turn, min_turn_sec=self.config.notify_min_turn_sec, away=away
        ):
            return {}

        hold = away and wait > 0 and event.can_continue
        text = hooks.format_stop(event, info, awaiting_reply=hold, turn_seconds=turn)
        if not hold:
            await self._send(text)
            return {}

        waiter = self._new_waiter(text)
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("▶️ Continue", callback_data=f"hk:{waiter.token}:go"),
                    InlineKeyboardButton("⏹ Let it stop", callback_data=f"hk:{waiter.token}:stop"),
                ]
            ]
        )
        result = await self._ask(waiter, markup, wait)
        if result is None:
            await self._stamp(waiter.message_id, waiter.text, "⌛ _No reply — the agent stopped\\._")
            return {}
        action, reply = result
        if action == "reply":
            await self._stamp(
                waiter.message_id, waiter.text, f"↩️ _Sent to the agent:_ {md2(short(reply, 300))}"
            )
            self.state.update_agent("executing", "remote reply")
            return hooks.stop_output(reply)
        if action == "go":
            await self._stamp(waiter.message_id, waiter.text, "▶️ _Told the agent to continue\\._")
            self.state.update_agent("executing", "remote continue")
            return hooks.stop_output(hooks.GO_ON_REPLY)
        await self._stamp(waiter.message_id, waiter.text, "⏹ _Agent stopped\\._")
        return {}

    # ------------------------------------------------------------------
    # Tool watchdog (PreToolUse → PostToolUse)
    # ------------------------------------------------------------------
    @staticmethod
    def _tool_key(event: hooks.HookEvent) -> str:
        return f"{event.conversation_id}:{event.tool_id}"

    def _on_pre_tool(self, event: hooks.HookEvent) -> Dict[str, Any]:
        summary = event.tool_args.get("toolSummary")
        detail = summary if isinstance(summary, str) and summary else event.tool_name
        self.state.update_agent("executing", detail)
        delay = self.config.approval_nudge_sec
        if delay > 0 and event.tool_id:
            key = self._tool_key(event)
            old = self._tools.pop(key, None)
            if old is not None and old.task is not None:
                old.task.cancel()
            watch = _ToolWatch(event=event)
            watch.task = asyncio.create_task(self._nudge_later(key, watch, delay))
            self._tools[key] = watch
            while len(self._tools) > MAX_WATCHED_TOOLS:
                stale = self._tools.pop(next(iter(self._tools)))
                if stale.task is not None:
                    stale.task.cancel()
        return hooks.default_output(hooks.PRE_TOOL_USE)

    async def _nudge_later(self, key: str, watch: _ToolWatch, delay: int) -> None:
        await asyncio.sleep(delay)
        if self._tools.get(key) is not watch or not self._pushes_on():
            return
        watch.text = hooks.format_tool_nudge(watch.event, after_sec=delay)
        self.state.update_agent("waiting", f"approval? {watch.event.tool_name}")
        msg = await self._send(watch.text)
        if msg is not None:
            watch.message_id = msg.message_id

    async def _on_post_tool(self, event: hooks.HookEvent) -> None:
        watch = self._tools.pop(self._tool_key(event), None)
        if watch is None:
            return
        if watch.task is not None:
            watch.task.cancel()
        if watch.message_id is not None:
            outcome = (
                f"❌ _It didn't go through:_ {md2(short(event.error, 200))}"
                if event.error
                else "✅ _It went through\\._"
            )
            await self._stamp(watch.message_id, watch.text, outcome)

    async def _forget_tools(self, conversation_id: str, outcome: str) -> None:
        prefix = f"{conversation_id}:"
        for key in [k for k in self._tools if k.startswith(prefix)]:
            watch = self._tools.pop(key)
            if watch.task is not None:
                watch.task.cancel()
            if watch.message_id is not None:
                await self._stamp(watch.message_id, watch.text, outcome)

    def watched_tools(self) -> int:
        return len(self._tools)

    # ------------------------------------------------------------------
    # Stop waiters
    # ------------------------------------------------------------------
    def _new_waiter(self, text: str) -> _Waiter:
        token = secrets.token_hex(4)
        while token in self._waiters:  # pragma: no cover - 32-bit collision
            token = secrets.token_hex(4)
        waiter = _Waiter(
            token=token,
            future=asyncio.get_running_loop().create_future(),
            text=text,
        )
        self._waiters[token] = waiter
        return waiter

    async def _ask(
        self, waiter: _Waiter, markup: InlineKeyboardMarkup, wait: int
    ) -> Optional[Tuple[str, str]]:
        try:
            msg = await self._send(waiter.text, markup)
            if msg is None:
                return None
            waiter.message_id = msg.message_id
            try:
                return await asyncio.wait_for(asyncio.shield(waiter.future), timeout=wait)
            except asyncio.TimeoutError:
                return None
        finally:
            self._waiters.pop(waiter.token, None)

    def pending(self) -> int:
        return len(self._waiters)

    def resolve_reply(
        self, text: str, reply_to_message_id: Any = None, *, allow_fallback: bool = True
    ) -> bool:
        """Hand a Telegram text message to a Stop hook that is waiting for one.

        A message sent as a Telegram *reply* to a notification goes to that
        notification's hook; otherwise (when ``allow_fallback``) to the most
        recent one. Returns False when nobody was waiting.
        """
        open_ = [w for w in self._waiters.values() if not w.future.done()]
        if not open_:
            return False
        target = None
        if isinstance(reply_to_message_id, int):
            target = next((w for w in open_ if w.message_id == reply_to_message_id), None)
        if target is None:
            if not allow_fallback:
                return False
            target = max(open_, key=lambda w: w.created_at)
        target.future.set_result(("reply", text))
        return True

    def resolve_callback(self, token: str, action: str) -> Optional[str]:
        """Resolve a button tap. Returns the toast text, or None if expired."""
        waiter = self._waiters.get(token)
        if waiter is None or waiter.future.done() or action not in {"go", "stop"}:
            return None
        waiter.future.set_result((action, ""))
        return "▶️ Continuing" if action == "go" else "⏹ Stopping"

    def release_all(self) -> int:
        """Let every held Stop hook go (Away mode turned off, or shutdown)."""
        released = 0
        for waiter in list(self._waiters.values()):
            if not waiter.future.done():
                waiter.future.set_result(("release", ""))
                released += 1
        return released

    # ------------------------------------------------------------------
    # Telegram
    # ------------------------------------------------------------------
    async def _send(self, text: str, markup: Optional[InlineKeyboardMarkup] = None):
        try:
            return await self.bot.send_message(
                chat_id=self.config.authorized_chat_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=markup,
            )
        except TelegramError as exc:
            logger.error("Hook notification failed: %s", exc)
            return None

    async def _stamp(self, message_id: Optional[int], text: str, outcome: str) -> None:
        """Strip the buttons and append the outcome — an edit, so no new ping."""
        if message_id is None:
            return
        try:
            await self.bot.edit_message_text(
                chat_id=self.config.authorized_chat_id,
                message_id=message_id,
                text=f"{text}\n\n{outcome}",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=None,
            )
        except TelegramError as exc:
            logger.debug("Could not stamp hook outcome: %s", exc)
