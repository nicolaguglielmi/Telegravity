"""`telegravity hook` client + install-hooks / uninstall-hooks."""

import io
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from telegravity import hook_cli, hooks, paths, server

from .test_hooks import PRE_TOOL_PAYLOAD, STOP_PAYLOAD


def _run(payload, argv=None, raw=None):
    out = io.StringIO()
    stdin = io.StringIO(raw if raw is not None else json.dumps(payload))
    assert hook_cli.run_hook(argv or [], stdin=stdin, stdout=out) == 0
    return json.loads(out.getvalue())


@pytest.fixture
def no_server(monkeypatch):
    def unavailable(payload, wait):
        raise hook_cli.ServerUnavailable("down")

    monkeypatch.setattr(hook_cli, "ask_server", unavailable)


@pytest.fixture
def unconfigured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("AUTHORIZED_CHAT_ID", raising=False)
    monkeypatch.delenv("CHAT_ID", raising=False)


# ---------------------------------------------------------------------------
# run_hook
# ---------------------------------------------------------------------------
def test_server_answer_is_printed(monkeypatch):
    seen = {}

    def fake(payload, wait):
        seen["wait"] = wait
        return {"decision": "continue", "reason": "go"}

    monkeypatch.setattr(hook_cli, "ask_server", fake)
    assert _run(STOP_PAYLOAD, ["--wait", "42"]) == {"decision": "continue", "reason": "go"}
    assert seen["wait"] == 42


def test_pre_tool_never_prints_a_deny_by_omission(monkeypatch):
    monkeypatch.setattr(hook_cli, "ask_server", lambda p, w: {})
    assert _run(PRE_TOOL_PAYLOAD) == {"decision": "ask"}
    monkeypatch.setattr(hook_cli, "ask_server", lambda p, w: None)
    assert _run(PRE_TOOL_PAYLOAD) == {"decision": "ask"}


def test_crash_falls_back_to_default(monkeypatch):
    def boom(payload, wait):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(hook_cli, "ask_server", boom)
    assert _run(PRE_TOOL_PAYLOAD) == {"decision": "ask"}
    assert _run(STOP_PAYLOAD) == {}


@pytest.mark.parametrize("raw", ["", "not json", "[1, 2]"])
def test_garbage_stdin(raw, no_server, unconfigured):
    assert _run(None, raw=raw) == {}


def test_no_server_no_config_stays_quiet(no_server, unconfigured, capsys):
    assert _run(STOP_PAYLOAD) == {}
    assert _run(PRE_TOOL_PAYLOAD) == {"decision": "ask"}
    assert "not configured" in capsys.readouterr().err


def test_data_dir_flag(no_server, unconfigured, tmp_path, monkeypatch):
    target = tmp_path / "elsewhere"
    _run(PRE_TOOL_PAYLOAD, ["--data-dir", str(target)])
    assert paths.DATA_DIR == target.resolve()


# ---------------------------------------------------------------------------
# direct_push (no server running)
# ---------------------------------------------------------------------------
@pytest.fixture
def fake_bot_cls(monkeypatch):
    bot = MagicMock()
    bot.send_message = AsyncMock()
    bot.__aenter__ = AsyncMock(return_value=bot)
    bot.__aexit__ = AsyncMock(return_value=False)
    cls = MagicMock(return_value=bot)
    import telegram

    monkeypatch.setattr(telegram, "Bot", cls)
    return cls, bot


def test_direct_push_sends_notification(no_server, config, fake_bot_cls):
    cls, bot = fake_bot_cls
    assert _run({**STOP_PAYLOAD, "transcriptPath": ""}) == {}
    cls.assert_called_once_with(token="test-token")
    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == 42
    assert "is waiting for you" in kwargs["text"]
    assert "Reply to this message" not in kwargs["text"]  # one-way


def test_direct_push_respects_push_off(no_server, config, fake_bot_cls, data_dir):
    _, bot = fake_bot_cls
    paths.STATE_FILE.write_text(json.dumps({"notify_enabled": False}))
    assert _run(STOP_PAYLOAD) == {}
    bot.send_message.assert_not_called()


def test_direct_push_skips_user_cancel(no_server, config, fake_bot_cls, data_dir):
    _, bot = fake_bot_cls
    paths.STATE_FILE.write_text("[]")  # unreadable flags → defaults
    assert _run({**STOP_PAYLOAD, "terminationReason": "USER_CANCELED"}) == {}
    bot.send_message.assert_not_called()


def test_direct_push_ignores_pre_tool(no_server, config, fake_bot_cls):
    _, bot = fake_bot_cls
    assert _run(PRE_TOOL_PAYLOAD) == {"decision": "ask"}
    bot.send_message.assert_not_called()


# ---------------------------------------------------------------------------
# ask_server edge cases
# ---------------------------------------------------------------------------
def test_ask_server_without_endpoint(data_dir):
    with pytest.raises(hook_cli.ServerUnavailable):
        hook_cli.ask_server(STOP_PAYLOAD, 1)


@pytest.mark.skipif(os.name != "posix", reason="pid probe is POSIX-only")
def test_ask_server_dead_pid(data_dir):
    paths.HOOK_ENDPOINT.write_text(json.dumps({"port": 1, "token": "t", "pid": 2**22 + 12345}))
    with pytest.raises(hook_cli.ServerUnavailable, match="no running server"):
        hook_cli.ask_server(STOP_PAYLOAD, 1)


def test_ask_server_connection_refused(data_dir):
    import socket

    with socket.socket() as s:  # grab a free port, then close it
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    hooks.write_endpoint(port, "t")
    with pytest.raises(hook_cli.ServerUnavailable):
        hook_cli.ask_server(STOP_PAYLOAD, 1)


def test_pid_alive_helpers():
    assert hook_cli._pid_alive(os.getpid())
    assert hook_cli._pid_alive("not-an-int")


# ---------------------------------------------------------------------------
# install-hooks / uninstall-hooks
# ---------------------------------------------------------------------------
def test_install_writes_plugin(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("TELEGRAVITY_DATA_DIR", raising=False)
    target = tmp_path / "plugins" / "telegravity"
    assert hook_cli.main(["install-hooks", "--dir", str(target), "--python", "/py"]) == 0
    manifest = json.loads((target / "plugin.json").read_text())
    assert manifest["name"] == "telegravity"
    spec = json.loads((target / "hooks.json").read_text())["telegravity"]
    assert spec["Stop"][0]["command"] == "/py -m telegravity hook --wait 600"
    assert spec["Stop"][0]["timeout"] == 630
    for event in ("PreToolUse", "PostToolUse"):
        group = spec[event][0]
        assert group["matcher"] == "run_command"
        assert group["hooks"][0]["command"] == "/py -m telegravity hook --wait 600"
        assert group["hooks"][0]["timeout"] == 15
    assert "Restart Antigravity" in capsys.readouterr().out


def test_install_matcher_wait_and_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAVITY_DATA_DIR", "/my data")
    target = tmp_path / "p"
    hook_cli.main([
        "install-hooks", "--dir", str(target), "--python", "/py",
        "--matcher", "run_command|write_to_file", "--wait", "120",
    ])
    spec = json.loads((target / "hooks.json").read_text())["telegravity"]
    assert spec["PostToolUse"][0]["matcher"] == "run_command|write_to_file"
    stop = spec["Stop"][0]
    assert stop["command"] == "/py -m telegravity hook --wait 120 --data-dir '/my data'"
    assert stop["timeout"] == 150


def test_install_without_tool_watch(tmp_path):
    target = tmp_path / "p"
    hook_cli.main(["install-hooks", "--dir", str(target), "--no-tool-watch"])
    spec = json.loads((target / "hooks.json").read_text())["telegravity"]
    assert list(spec) == ["Stop"]


def test_install_print_only(tmp_path, capsys):
    assert hook_cli.main(["install-hooks", "--print", "--dir", str(tmp_path / "x")]) == 0
    assert "Stop" in json.loads(capsys.readouterr().out)["telegravity"]
    assert not (tmp_path / "x").exists()


def test_install_refuses_foreign_dir(tmp_path):
    target = tmp_path / "telegravity"
    target.mkdir()
    (target / "plugin.json").write_text('{"name": "someone-else"}')
    assert hook_cli.main(["install-hooks", "--dir", str(target)]) == 1
    assert hook_cli.main(["install-hooks", "--dir", str(target), "--force"]) == 0
    assert json.loads((target / "plugin.json").read_text())["name"] == "telegravity"


def test_install_is_idempotent(tmp_path):
    target = tmp_path / "telegravity"
    assert hook_cli.main(["install-hooks", "--dir", str(target)]) == 0
    assert hook_cli.main(["install-hooks", "--dir", str(target), "--no-tool-watch"]) == 0
    assert "PreToolUse" not in json.loads((target / "hooks.json").read_text())["telegravity"]


def test_uninstall(tmp_path, capsys):
    target = tmp_path / "telegravity"
    assert hook_cli.main(["uninstall-hooks", "--dir", str(target)]) == 0
    assert "Nothing to remove" in capsys.readouterr().out
    hook_cli.main(["install-hooks", "--dir", str(target)])
    assert hook_cli.main(["uninstall-hooks", "--dir", str(target)]) == 0
    assert not target.exists()


def test_uninstall_leaves_foreign_dir(tmp_path):
    target = tmp_path / "telegravity"
    target.mkdir()
    (target / "plugin.json").write_text("not json")
    assert hook_cli.main(["uninstall-hooks", "--dir", str(target)]) == 1
    assert target.exists()


def test_default_plugin_dir_is_global_antigravity_config():
    d = hook_cli.default_plugin_dir()
    assert d.parts[-4:] == (".gemini", "config", "plugins", "telegravity")


def test_server_main_dispatches_hook_commands(tmp_path):
    with pytest.raises(SystemExit) as exc:
        server.main(["install-hooks", "--print"])
    assert exc.value.code == 0
