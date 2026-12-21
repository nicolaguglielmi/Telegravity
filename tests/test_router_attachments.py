"""Inbound images: photos and image documents are downloaded and queued."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import TelegramError

import telegravity.paths as paths
from telegravity.ui.pending import PendingRegistry
from telegravity.ui.router import (
    MAX_ATTACHMENT_BYTES,
    USER_STATE_AGENT,
    USER_STATE_SHELL,
    Router,
    _image_attachment,
)

from .test_router import FakeMessenger


def _downloadable(unique_id="AQADabc-_1", size=1234, payload=b"\x89PNG fake", fail=None):
    item = MagicMock()
    item.file_unique_id = unique_id
    item.file_size = size
    tg_file = MagicMock()

    async def _download(dest):
        if fail is not None:
            raise fail
        Path(dest).write_bytes(payload)
        return Path(dest)

    tg_file.download_to_drive = AsyncMock(side_effect=_download)
    item.get_file = AsyncMock(return_value=tg_file)
    return item


def make_media_update(*, photo=None, document=None, caption=None, user_id=42):
    upd = MagicMock()
    upd.callback_query = None
    msg = MagicMock()
    msg.text = None
    msg.caption = caption
    msg.photo = photo or ()
    msg.document = document
    msg.chat_id = user_id
    msg.from_user.first_name = "Tester"
    msg.from_user.id = user_id
    upd.message = msg
    return upd


def _image_doc(mime="image/png", file_name="screen.png", **kw):
    doc = _downloadable(**kw)
    doc.mime_type = mime
    doc.file_name = file_name
    return doc


@pytest.fixture
def router(state, config):
    messenger = FakeMessenger()
    return Router(state, config, messenger, PendingRegistry(ttl_seconds=60)), messenger


def _queued(r):
    return [m for m in r.state.message_buffer if "[image:" in m]


def test_photo_in_chat_mode_is_downloaded_and_queued(router):
    r, messenger = router
    r.state.chat_mode = True
    small, large = _downloadable("small"), _downloadable("large")
    asyncio.run(r.handle_message(make_media_update(photo=[small, large], caption="fix this")))

    large.get_file.assert_awaited_once()
    small.get_file.assert_not_awaited()
    files = list(paths.INBOX_DIR.iterdir())
    assert len(files) == 1 and files[0].name.endswith("_large.jpg")
    queued = _queued(r)
    assert len(queued) == 1
    assert "fix this [image: " in queued[0] and str(files[0]) in queued[0]
    assert any("Queued for the agent" in t and "fix this" in t for _, t in messenger.plain)


def test_photo_without_caption_queues_path_only(router):
    r, messenger = router
    r.state.chat_mode = True
    asyncio.run(r.handle_message(make_media_update(photo=[_downloadable()])))
    queued = _queued(r)
    assert len(queued) == 1 and ": [image: " in queued[0]
    assert any("image" in t for _, t in messenger.plain)


def test_image_document_keeps_extension(router):
    r, _ = router
    r.state.chat_mode = True
    asyncio.run(r.handle_message(make_media_update(document=_image_doc(file_name="Shot.PNG"))))
    (saved,) = paths.INBOX_DIR.iterdir()
    assert saved.suffix == ".png"


def test_image_document_without_name_guesses_extension(router):
    r, _ = router
    r.state.chat_mode = True
    asyncio.run(
        r.handle_message(make_media_update(document=_image_doc(mime="image/png", file_name=None)))
    )
    (saved,) = paths.INBOX_DIR.iterdir()
    assert saved.suffix == ".png"


def test_weird_extension_is_dropped():
    msg = MagicMock()
    msg.photo = ()
    msg.document = _image_doc(file_name="evil.png;rm -rf")
    _, ext = _image_attachment(msg)
    assert ext == ""


def test_unique_id_is_sanitized(router):
    r, _ = router
    r.state.chat_mode = True
    asyncio.run(r.handle_message(make_media_update(photo=[_downloadable("../../etc/x")])))
    (saved,) = paths.INBOX_DIR.iterdir()
    assert saved.parent == paths.INBOX_DIR
    assert "/" not in saved.name and ".." not in saved.name


def test_non_image_document_is_ignored(router):
    r, messenger = router
    r.state.chat_mode = True
    doc = _image_doc(mime="application/pdf", file_name="a.pdf")
    asyncio.run(r.handle_message(make_media_update(document=doc)))
    doc.get_file.assert_not_awaited()
    assert _queued(r) == [] and messenger.plain == []


def test_sticker_like_update_is_ignored(router):
    r, messenger = router
    r.state.chat_mode = True
    asyncio.run(r.handle_message(make_media_update()))
    assert _queued(r) == [] and messenger.plain == [] and messenger.menus == []


def test_image_without_chat_mode_explains(router):
    r, messenger = router
    r.state.chat_mode = False
    photo = _downloadable()
    asyncio.run(r.handle_message(make_media_update(photo=[photo])))
    photo.get_file.assert_not_awaited()
    assert _queued(r) == []
    assert any("Chat Mode" in t for _, t in messenger.plain)


def test_image_after_ask_agent_is_queued_and_resets_state(router):
    r, messenger = router
    r.state.chat_mode = False
    r.state.set_user_state(USER_STATE_AGENT)
    asyncio.run(r.handle_message(make_media_update(photo=[_downloadable()], caption="look")))
    assert r.state.user_state == r.state.USER_STATE_IDLE
    assert len(_queued(r)) == 1
    assert any("Dashboard" in m[1] for m in messenger.menus)


def test_image_during_text_dialog_is_rejected(router):
    r, messenger = router
    r.state.chat_mode = True
    r.state.set_user_state(USER_STATE_SHELL)
    photo = _downloadable()
    asyncio.run(r.handle_message(make_media_update(photo=[photo])))
    photo.get_file.assert_not_awaited()
    assert r.state.user_state == USER_STATE_SHELL
    assert any("expects text" in t for _, t in messenger.plain)


def test_oversized_image_is_rejected(router):
    r, messenger = router
    r.state.chat_mode = True
    photo = _downloadable(size=MAX_ATTACHMENT_BYTES + 1)
    asyncio.run(r.handle_message(make_media_update(photo=[photo])))
    photo.get_file.assert_not_awaited()
    assert _queued(r) == []
    assert any("20 MB" in t for _, t in messenger.plain)


def test_download_failure_is_reported(router):
    r, messenger = router
    r.state.chat_mode = True
    photo = _downloadable(fail=TelegramError("boom"))
    asyncio.run(r.handle_message(make_media_update(photo=[photo])))
    assert _queued(r) == []
    assert any("Couldn't download" in t and "boom" in t for _, t in messenger.plain)


def test_message_tag_includes_workspace(router, tmp_path):
    r, _ = router
    r.state.chat_mode = True
    r.state.workspaces = ["Alpha"]
    r.state.workspace_paths = {"Alpha": str(tmp_path)}
    r.state.select_workspace("Alpha")
    asyncio.run(r.handle_message(make_media_update(photo=[_downloadable()])))
    (queued,) = _queued(r)
    assert "workspace=Alpha" in queued


def test_inbox_dir_follows_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAVITY_DATA_DIR", str(tmp_path / "d"))
    paths.refresh()
    assert paths.INBOX_DIR == (tmp_path / "d").resolve() / "inbox"
