"""``telegravity hook`` / ``install-hooks`` / ``uninstall-hooks``.

``telegravity hook`` is the command Antigravity runs from ``hooks.json``: it
reads the event on stdin and prints the hook's answer on stdout. It forwards
the event to the running Telegravity server (see ``hook_bridge``), which owns
the Telegram long-poll and so can also wait for your reply. When no server is
running it still delivers the notification by calling the Bot API directly —
one-way, but you get the ping.

Whatever goes wrong, it prints a valid answer and exits 0: a hook must never
break the agent. For ``PreToolUse`` that answer is ``ask`` — Antigravity reads
an empty ``{}`` as *deny*.

``install-hooks`` writes an Antigravity plugin (``plugin.json`` + ``hooks.json``)
under ``~/.gemini/config/plugins/telegravity`` so every project, in the IDE and
in ``agy``, gets the hooks.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import hooks, paths

DEFAULT_WAIT_SEC = 600
PLUGIN_NAME = "telegravity"
HOOK_NAME = "telegravity"
_CONNECT_TIMEOUT = 2.0


def _err(msg: str) -> None:
    print(f"telegravity hook: {msg}", file=sys.stderr)


class ServerUnavailable(Exception):
    """No live Telegravity server to forward the event to."""


# ---------------------------------------------------------------------------
# telegravity hook
# ---------------------------------------------------------------------------
def _pid_alive(pid: Any) -> bool:
    if os.name != "posix" or not isinstance(pid, int):
        return True  # can't check cheaply/safely: let the connect decide
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def ask_server(payload: Dict[str, Any], wait: int) -> Optional[Dict[str, Any]]:
    """Forward the event to the running server; return its hook output."""
    endpoint = hooks.read_endpoint()
    if not endpoint or not _pid_alive(endpoint.get("pid")):
        raise ServerUnavailable("no running server")
    request = json.dumps(
        {"token": endpoint.get("token", ""), "wait": wait, "payload": payload}
    ).encode() + b"\n"
    try:
        sock = socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=_CONNECT_TIMEOUT)
    except OSError as exc:
        raise ServerUnavailable(str(exc)) from exc
    with sock:
        sock.settimeout(wait + 15)
        sock.sendall(request)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    try:
        response = json.loads(buf or b"{}")
    except ValueError as exc:
        raise ServerUnavailable("garbled response") from exc
    if not isinstance(response, dict) or "error" in response:
        raise ServerUnavailable(str(response.get("error") if isinstance(response, dict) else response))
    output = response.get("output")
    return output if isinstance(output, dict) else None


def _read_flags() -> Dict[str, Any]:
    try:
        data = json.loads(paths.STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def direct_push(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """No server: send the Stop notification straight through the Bot API.

    ``sendMessage`` doesn't conflict with another process's long-poll, so this
    is safe even if a server we couldn't reach is in fact running.
    """
    event = hooks.HookEvent.from_payload(payload)
    if event.name != hooks.STOP:
        return hooks.default_output(event.name)

    from .config import Config, ConfigError

    try:
        config = Config.load()
    except ConfigError as exc:
        _err(f"not configured, skipping notification ({exc})")
        return {}
    if not _read_flags().get("notify_enabled", True):
        return {}
    info = hooks.read_transcript(event.transcript_path)
    turn = info.turn_seconds()
    if not hooks.should_push_stop(
        event, turn_seconds=turn, min_turn_sec=config.notify_min_turn_sec, away=False
    ):
        return {}
    text = hooks.format_stop(event, info, awaiting_reply=False, turn_seconds=turn)

    from telegram import Bot
    from telegram.constants import ParseMode

    async def _send() -> None:
        async with Bot(token=config.telegram_token) as bot:
            await bot.send_message(
                chat_id=config.authorized_chat_id,
                text=text,
                parse_mode=ParseMode.MARKDOWN_V2,
            )

    asyncio.run(_send())
    return {}


def run_hook(argv: List[str], stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    parser = argparse.ArgumentParser(prog="telegravity hook")
    parser.add_argument(
        "--wait",
        type=int,
        default=DEFAULT_WAIT_SEC,
        help="seconds to hold the agent for a Telegram answer in Away mode",
    )
    parser.add_argument("--data-dir", default=None, help="Telegravity data dir, if relocated")
    args, _unknown = parser.parse_known_args(argv)
    wait = max(0, args.wait)
    if args.data_dir:
        os.environ["TELEGRAVITY_DATA_DIR"] = args.data_dir
        paths.refresh()

    try:
        payload = json.loads(stdin.read() or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event_name = str(payload.get("hookEventName") or "")
    output: Optional[Dict[str, Any]] = None
    try:
        try:
            output = ask_server(payload, wait)
        except ServerUnavailable:
            output = direct_push(payload)
    except Exception as exc:  # never break the agent
        _err(f"{type(exc).__name__}: {exc}")
        output = None

    if not isinstance(output, dict):
        output = hooks.default_output(event_name)
    if event_name == hooks.PRE_TOOL_USE and "decision" not in output:
        output = hooks.default_output(event_name)
    stdout.write(json.dumps(output))
    stdout.flush()
    return 0


# ---------------------------------------------------------------------------
# telegravity install-hooks / uninstall-hooks
# ---------------------------------------------------------------------------
def default_plugin_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME


def hook_command(python: str, wait: int, data_dir: Optional[str] = None) -> str:
    argv = [python, "-m", "telegravity", "hook", "--wait", str(wait)]
    if data_dir:
        argv += ["--data-dir", data_dir]
    if os.name == "nt":  # pragma: no cover - cmd /c quoting
        return subprocess.list2cmdline(argv)
    return " ".join(shlex.quote(a) for a in argv)


def build_hooks_json(
    *,
    python: str,
    wait: int,
    tool_watch: bool,
    matcher: str,
    data_dir: Optional[str] = None,
) -> Dict[str, Any]:
    command = hook_command(python, wait, data_dir)
    # Antigravity kills a hook after `timeout`; keep the Stop one past our wait.
    spec: Dict[str, Any] = {
        "Stop": [{"type": "command", "command": command, "timeout": wait + 30}]
    }
    if tool_watch:
        quick = {"type": "command", "command": command, "timeout": 15}
        spec["PreToolUse"] = [{"matcher": matcher, "hooks": [dict(quick)]}]
        spec["PostToolUse"] = [{"matcher": matcher, "hooks": [dict(quick)]}]
    return {HOOK_NAME: spec}


def _is_ours(plugin_dir: Path) -> bool:
    try:
        manifest = json.loads((plugin_dir / "plugin.json").read_text())
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("name") == PLUGIN_NAME


def install(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="telegravity install-hooks",
        description="Install Telegravity's push-notification hooks into Antigravity.",
    )
    parser.add_argument("--dir", type=Path, default=None, help="plugin directory to write")
    parser.add_argument("--wait", type=int, default=DEFAULT_WAIT_SEC,
                        help="Away mode: seconds to hold the agent for your answer (default 600)")
    parser.add_argument("--no-tool-watch", dest="tool_watch", action="store_false",
                        help="skip the PreToolUse/PostToolUse watchdog that pings you "
                             "when a tool seems stuck on a permission prompt")
    parser.add_argument("--matcher", default="run_command",
                        help="tools the watchdog follows (regex, default run_command)")
    parser.add_argument("--python", default=sys.executable, help="interpreter the hook runs with")
    parser.add_argument("--force", action="store_true",
                        help="overwrite a plugin directory Telegravity didn't create")
    parser.add_argument("--print", dest="print_only", action="store_true",
                        help="print hooks.json instead of writing it")
    args = parser.parse_args(argv)

    wait = max(0, min(args.wait, 3600))
    # The hook runs with Antigravity's environment, not the MCP server's `env`
    # block — so a relocated data dir has to be baked into the command.
    spec = build_hooks_json(
        python=args.python,
        wait=wait,
        tool_watch=args.tool_watch,
        matcher=args.matcher,
        data_dir=os.environ.get("TELEGRAVITY_DATA_DIR") or None,
    )
    if args.print_only:
        print(json.dumps(spec, indent=2))
        return 0

    plugin_dir: Path = args.dir or default_plugin_dir()
    if plugin_dir.exists() and not _is_ours(plugin_dir) and not args.force:
        print(f"✗ {plugin_dir} exists and isn't Telegravity's plugin (use --force).", file=sys.stderr)
        return 1
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(json.dumps({
        "name": PLUGIN_NAME,
        "homepage": "https://github.com/nicolaguglielmi/Telegravity",
        "repository": "https://github.com/nicolaguglielmi/Telegravity",
    }, indent=2) + "\n")
    (plugin_dir / "hooks.json").write_text(json.dumps(spec, indent=2) + "\n")

    print(f"✓ Antigravity hooks installed in {plugin_dir}")
    print("  • Stop → Telegram push when the agent finishes, errors, or hits a limit")
    if args.tool_watch:
        print(f"  • Pre/PostToolUse ({args.matcher}) → push when one seems stuck on a "
              "permission prompt")
    print("  Restart Antigravity (and any running agy session) to load them.")
    print("  In Telegram: /notify toggles pushes; /away holds the turn so you can reply.")
    return 0


def uninstall(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="telegravity uninstall-hooks")
    parser.add_argument("--dir", type=Path, default=None)
    args = parser.parse_args(argv)
    plugin_dir: Path = args.dir or default_plugin_dir()
    if not plugin_dir.exists():
        print(f"Nothing to remove at {plugin_dir}.")
        return 0
    if not _is_ours(plugin_dir):
        print(f"✗ {plugin_dir} isn't Telegravity's plugin — left untouched.", file=sys.stderr)
        return 1
    shutil.rmtree(plugin_dir)
    print(f"✓ Removed {plugin_dir}. Restart Antigravity to unload the hooks.")
    return 0


COMMANDS = {
    "hook": run_hook,
    "install-hooks": install,
    "uninstall-hooks": uninstall,
}


def main(argv: List[str]) -> int:
    return COMMANDS[argv[0]](argv[1:])
