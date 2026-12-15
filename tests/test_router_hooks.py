"""Telegram side of the hooks: /notify, /away, hook buttons, reply routing."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegravity.hook_bridge import HookBridge

from telegravity import paths
from telegravity.config import Config, ConfigError
from telegravity.ui import views
from telegravity.ui.pending import PendingRegistry
from telegravity.ui.router import USER_STATE_AGENT, Router

from .test_hooks import STOP_PAYLOAD
from .test_router import FakeMessenger, make_update


@pytest.fixture
def bot():
    bot = AsyncMock()
    msg = MagicMock()
    msg.message_id = 777
    bot.send_message.return_value = msg
    return bot


@pytest.fixture
def setup(state, config, bot):
    bridge = HookBridge(bot, state, config)
    messenger = FakeMessenger()
    router = Router(state, config, messenger, PendingRegistry(ttl_seconds=60), hooks=bridge)
    return router, bridge, messenger


async def _until(cond):
    for _ in range(300):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timeout")


def _reply_update(text, reply_to_id=None):
    upd = make_update(text)
    if reply_to_id is None:
        upd.message.reply_to_message = None
    else:
        upd.message.reply_to_message = MagicMock()
        upd.message.reply_to_message.message_id = reply_to_id
    return upd


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
async def test_notify_command_toggles_and_persists(setup, state):
    router, _, messenger = setup
    await router.handle_message(make_update("/notify"))
    assert state.notify_enabled is False
    assert "OFF" in messenger.plain[-1][1]
    assert json.loads(paths.STATE_FILE.read_text())["notify_enabled"] is False
    await router.handle_message(make_update("/notify"))
    assert state.notify_enabled is True
    assert "ON" in messenger.plain[-1][1]


async def test_away_command_toggles_and_releases(setup, state):
    router, bridge, messenger = setup
    await router.handle_message(make_update("/away"))
    assert state.away_mode is True
    assert "Away mode ON" in messenger.plain[-1][1]

    held = asyncio.create_task(bridge.handle({**STOP_PAYLOAD, "transcriptPath": ""}, wait=30))
    await _until(lambda: bridge.pending() == 1)
    await router.handle_message(make_update("/away"))
    assert state.away_mode is False
    assert "Released 1 waiting hook" in messenger.plain[-1][1]
    assert await held == {}


async def test_away_off_without_bridge(state, config):
    messenger = FakeMessenger()
    router = Router(state, config, messenger, PendingRegistry(ttl_seconds=60))
    state.away_mode = True
    await router.handle_message(make_update("/away"))
    assert "Away mode OFF" in messenger.plain[-1][1]
    assert "Released" not in messenger.plain[-1][1]


# ---------------------------------------------------------------------------
# Reply routing
# ---------------------------------------------------------------------------
async def test_plain_text_goes_to_waiting_stop_hook(setup, state):
    router, bridge, messenger = setup
    state.away_mode = True
    state.chat_mode = True  # the waiting hook wins over Chat Mode
    held = asyncio.create_task(bridge.handle({**STOP_PAYLOAD, "transcriptPath": ""}, wait=30))
    await _until(lambda: bridge.pending() == 1)
    await router.handle_message(_reply_update("now write the docs"))
    out = await held
    assert "now write the docs" in out["reason"]
    assert state.message_buffer == []  # not double-queued for check_telegram_updates
    assert "hook: now write the docs" in paths.ACTIVITY_LOG.read_text()


async def test_dialog_input_is_not_hijacked(setup, state):
    router, bridge, messenger = setup
    state.away_mode = True
    held = asyncio.create_task(bridge.handle({**STOP_PAYLOAD, "transcriptPath": ""}, wait=30))
    await _until(lambda: bridge.pending() == 1)
    state.set_user_state(USER_STATE_AGENT)
    await router.handle_message(_reply_update("queued prompt"))
    assert not held.done()
    assert "queued prompt" in state.message_buffer[-1]
    # …but an explicit Telegram reply to the notification still reaches the hook.
    state.set_user_state(USER_STATE_AGENT)
    await router.handle_message(_reply_update("for the hook", reply_to_id=777))
    assert "for the hook" in (await held)["reason"]


async def test_no_waiter_falls_through_to_chat_mode(setup, state):
    router, _, messenger = setup
    state.chat_mode = True
    await router.handle_message(_reply_update("hello"))
    assert "hello" in state.message_buffer[-1]


# ---------------------------------------------------------------------------
# Buttons
# ---------------------------------------------------------------------------
async def test_hook_button_resolves_waiter(setup, state):
    router, bridge, _ = setup
    state.away_mode = True
    held = asyncio.create_task(bridge.handle({**STOP_PAYLOAD, "transcriptPath": ""}, wait=30))
    await _until(lambda: bridge.pending() == 1)
    token = next(iter(bridge._waiters))
    upd = make_update(callback_data=f"hk:{token}:go")
    await router.handle_callback(upd)
    upd.callback_query.answer.assert_awaited_with("▶️ Continuing")
    assert (await held)["decision"] == "continue"


async def test_expired_hook_button(setup):
    router, _, _ = setup
    upd = make_update(callback_data="hk:deadbeef:go")
    await router.handle_callback(upd)
    upd.callback_query.answer.assert_awaited_with("⏰ Expired — the agent already moved on")
    upd.callback_query.edit_message_reply_markup.assert_awaited()


async def test_expired_hook_button_edit_failure_is_swallowed(setup):
    router, _, _ = setup
    upd = make_update(callback_data="hk:x")
    upd.callback_query.edit_message_reply_markup.side_effect = RuntimeError("gone")
    await router.handle_callback(upd)


async def test_dashboard_toggles(setup, state):
    router, _, messenger = setup
    state.current_workspace = None
    upd = make_update(callback_data="ui_notify_toggle")
    await router.handle_callback(upd)
    assert state.notify_enabled is False
    upd = make_update(callback_data="ui_away_toggle")
    await router.handle_callback(upd)
    assert state.away_mode is True
    upd.callback_query.answer.assert_awaited_with("📱 Away mode: ON")


async def test_dashboard_away_off_reports_release(setup, state):
    router, bridge, _ = setup
    state.away_mode = True
    held = asyncio.create_task(bridge.handle({**STOP_PAYLOAD, "transcriptPath": ""}, wait=30))
    await _until(lambda: bridge.pending() == 1)
    upd = make_update(callback_data="ui_away_toggle")
    await router.handle_callback(upd)
    upd.callback_query.answer.assert_awaited_with("📱 Away mode: OFF · released 1")
    assert await held == {}


# ---------------------------------------------------------------------------
# Dashboard + state + config
# ---------------------------------------------------------------------------
def test_dashboard_shows_push_and_away(state, config):
    state.workspaces = ["Proj"]
    state.current_workspace = "Proj"
    text, markup = views.render_dashboard(state, config)
    assert "*Push* `ON`" in text and "*Away* `OFF`" in text
    assert "telegravity install-hooks" in text
    callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert "ui_notify_toggle" in callbacks and "ui_away_toggle" in callbacks

    state.hook_seen_at = 1.0
    state.away_mode = True
    text, _ = views.render_dashboard(state, config)
    assert "*Away* `ON`" in text
    assert "install-hooks" not in text


def test_flags_survive_restart(state, config):
    from telegravity.state import StateManager

    state.away_mode = True
    state.notify_enabled = False
    state.save_state()
    again = StateManager(config)
    assert again.away_mode is True
    assert again.notify_enabled is False
    assert again.hook_seen_at is None


def test_notify_min_turn_config(monkeypatch, config):
    assert config.notify_min_turn_sec == 30
    monkeypatch.setenv("TELEGRAVITY_NOTIFY_MIN_SEC", "0")
    assert Config.load().notify_min_turn_sec == 0
    monkeypatch.setenv("TELEGRAVITY_NOTIFY_MIN_SEC", "-5")
    assert Config.load().notify_min_turn_sec == 0
    monkeypatch.setenv("TELEGRAVITY_NOTIFY_MIN_SEC", "soon")
    with pytest.raises(ConfigError, match="TELEGRAVITY_NOTIFY_MIN_SEC"):
        Config.load()


def test_approval_nudge_config(monkeypatch, config):
    assert config.approval_nudge_sec == 60
    monkeypatch.setenv("TELEGRAVITY_APPROVAL_NUDGE_SEC", "0")
    assert Config.load().approval_nudge_sec == 0
