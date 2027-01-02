# -*- coding: utf-8 -*-
"""Wave 22 regression tests for undefined names and shadowed locals in media/banner/router modules."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

import banner_manager
import broadcaster
import common.database
import handlers.message_router as message_router
import post_helpers
import shared_state


def _make_bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=MagicMock(), message=message)


@pytest.mark.asyncio
async def test_banner_send_floodwait_raises_retry_after_not_unbound_re():
    """FloodWait in send_banner_message must raise TelegramRetryAfter, never UnboundLocalError on re."""
    bot = MagicMock()
    bot.id = 424242
    bot.send_photo = AsyncMock(side_effect=RuntimeError("Flood control exceeded. Retry in 17 seconds"))

    with patch.object(banner_manager, "get_banner_file", return_value=("test_banner.jpg", "fake_fid_123")), \
         patch.object(banner_manager, "is_video_banner", return_value=False):
        with pytest.raises(TelegramRetryAfter) as exc_info:
            await banner_manager.send_banner_message(
                bot=bot,
                chat_id=12345,
                caption="<b>Hello</b>",
                banner_name="test_banner.jpg",
            )

    assert exc_info.value.retry_after == 17


@pytest.mark.asyncio
async def test_banner_send_parse_entities_fallback_strips_html():
    """Entity-parse retry in send_banner_message uses module-level re cleanly."""
    bot = MagicMock()
    bot.id = 424242
    sent_msg = SimpleNamespace(message_id=99, photo=[SimpleNamespace(file_id="fid_ok")], video=None, animation=None)
    bot.send_photo = AsyncMock(side_effect=[
        RuntimeError("Bad Request: can't parse entities"),
        sent_msg,
    ])

    with patch.object(banner_manager, "get_banner_file", return_value=("test_banner.jpg", "fake_fid_123")), \
         patch.object(banner_manager, "is_video_banner", return_value=False):
        result = await banner_manager.send_banner_message(
            bot=bot,
            chat_id=12345,
            caption="<b>Unclosed",
            banner_name="test_banner.jpg",
            parse_mode="HTML",
        )

    assert result is sent_msg
    assert bot.send_photo.await_count == 2
    assert bot.send_photo.await_args_list[1].kwargs["caption"] == "Unclosed"
    assert bot.send_photo.await_args_list[1].kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_reaction_mimicry_cycle_db_fallback_parses_json(isolated_test_db):
    """DB fallback in run_reaction_mimicry_cycle parses JSON content instead of raising NameError."""
    post_num = 900123
    ts = time.time() - 180.0
    content_payload = {"type": "text", "text": "hello from sqlite fallback", "reactions": {"users": {}}}

    db = await common.database.get_pool()
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (post_num, "b", 555001, json.dumps(content_payload), ts),
    )
    await db.commit()

    old_messages = dict(shared_state.messages_storage)
    old_board_b = shared_state.board_data.get("b")
    shared_state.messages_storage.clear()
    shared_state.board_data["b"] = {"users": {"banned": set(), "active": set()}, "mutes": {}, "shadow_mutes": {}}

    seen_posts = []

    async def fake_decide(post, use_llm=False):
        seen_posts.append(post)
        return ("doomer", ["\U0001f44d"])

    fake_state = {"processed_post_nums": [], "persona_stats": {}, "total_reactions_placed": 0}
    try:
        with patch("reaction_mimicry_engine.load_mimicry_state", return_value=fake_state), \
             patch("reaction_mimicry_engine.save_mimicry_state"), \
             patch("reaction_mimicry_engine.decide_post_reactions", side_effect=fake_decide), \
             patch("reaction_mimicry_engine.get_or_assign_virtual_reactor", return_value=770100007), \
             patch("reaction_mimicry_worker._is_excluded_ai_or_system_post", return_value=False), \
             patch.object(message_router, "is_rate_limit_rejection_post", return_value=False), \
             patch.object(message_router, "apply_mimic_reaction_to_post", AsyncMock(return_value=True)), \
             patch.object(message_router.random, "uniform", return_value=1.0), \
             patch.object(message_router.random, "sample", side_effect=lambda seq, k: list(seq)[:k]):
            results = await message_router.run_reaction_mimicry_cycle(candidate_posts=None, bot_instance=MagicMock())
    finally:
        shared_state.messages_storage.clear()
        shared_state.messages_storage.update(old_messages)
        if old_board_b is None:
            shared_state.board_data.pop("b", None)
        else:
            shared_state.board_data["b"] = old_board_b

    assert len(seen_posts) == 1
    assert seen_posts[0]["post_num"] == post_num
    assert seen_posts[0]["content"]["text"] == "hello from sqlite fallback"
    assert len(results) == 1
    assert results[0]["post_num"] == post_num


@pytest.mark.asyncio
async def test_broadcaster_plain_media_fallback_nsfw_collage_reply_to_mid():
    """NSFW collage preview fallback must not raise UnboundLocalError on reply_to_mid and clears bad reply id."""
    uid = 101
    old_board_b = shared_state.board_data.get("b")
    shared_state.board_data["b"] = {
        "users": {"active": {uid}, "banned": set()},
        "user_settings": {uid: {"nsfw": True, "hide": set()}},
    }

    sent_msg = SimpleNamespace(message_id=777, photo=[SimpleNamespace(file_id="prev_fid_new")])
    bot = MagicMock()
    bot.send_photo = AsyncMock(side_effect=[
        _make_bad_request("Bad Request: can't parse entities"),
        _make_bad_request("Bad Request: message to be replied not found"),
        sent_msg,
    ])

    content = {
        "type": "document",
        "file_id": "doc_fid_123",
        "caption": "<b>collage</b>",
        "is_nsfw": True,
        "is_collage": True,
    }
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={uid},
        content=content,
        reply_info={uid: 555},
    )
    mb = broadcaster.MessageBroadcaster(cfg)
    mb.users_settings = {uid: {"nsfw": True, "hide": set()}}
    mb.common_formatted_body = "<b>collage</b>"
    mb._prepare_nsfw_collage_preview = AsyncMock(return_value=("prev_fid_old", None))
    mb._persist_uploaded_preview_file_id = AsyncMock()
    mb._build_collage_download_keyboard = MagicMock(return_value=None)

    try:
        res = await mb._send_one(uid, telegram_request_timeout_sec=10)
    finally:
        if old_board_b is None:
            shared_state.board_data.pop("b", None)
        else:
            shared_state.board_data["b"] = old_board_b

    assert res is sent_msg
    assert bot.send_photo.await_count == 3
    assert bot.send_photo.await_args_list[0].kwargs["reply_to_message_id"] == 555
    assert bot.send_photo.await_args_list[1].kwargs["reply_to_message_id"] == 555
    assert bot.send_photo.await_args_list[2].kwargs["reply_to_message_id"] is None


@pytest.mark.asyncio
async def test_broadcaster_build_lie_media_content_imports_helpers():
    """_build_lie_media_content resolves delivery_manager helpers without NameError or circular imports."""
    replacement = {
        "type": "photo",
        "file_id": "fake_archive_fid",
        "filename": "archive.jpg",
        "mime_type": "image/jpeg",
    }
    src_content = {"type": "photo", "file_id": "orig_fid", "post_num": 123, "caption": "hi"}

    with patch("delivery_manager._get_lie_archive_media", AsyncMock(return_value=replacement)) as mock_get:
        out = await broadcaster._build_lie_media_content(src_content, "b")

    mock_get.assert_awaited_once_with("b", "image", {"photo"}, 123)
    assert out["file_id"] == "fake_archive_fid"
    assert out["filename"] == "archive.jpg"
    assert src_content["file_id"] == "orig_fid"


@pytest.mark.asyncio
async def test_post_helpers_execute_auto_roast_imports_get_stream_active_users():
    """post_helpers exposes get_stream_active_users and uses it when ENABLE_MULTILANG is enabled."""
    assert post_helpers.get_stream_active_users is common.database.get_stream_active_users

    old_board_b = shared_state.board_data.get("b")
    post_helpers.board_data["b"] = {
        "users": {"active": {1, 2, 3}, "banned": {3}},
        "last_auto_roast_time": 0,
    }
    mock_enqueue = AsyncMock()
    mock_stream_users = AsyncMock(return_value={2, 99})

    try:
        with patch.object(post_helpers, "ENABLE_MULTILANG", True), \
             patch.object(post_helpers, "get_stream_active_users", mock_stream_users), \
             patch.object(post_helpers, "summarize_text_with_hf", AsyncMock(return_value='{"reply": true, "text": "test roast line"}')), \
             patch.object(post_helpers, "create_post", AsyncMock(return_value=501)), \
             patch.object(post_helpers, "format_header", AsyncMock(return_value="header")), \
             patch.object(post_helpers, "update_post_content", AsyncMock()), \
             patch.object(post_helpers, "enqueue_board_message", mock_enqueue), \
             patch("common.cyberchad_coordinator.can_fire_spontaneous", return_value=(True, "")), \
             patch("common.cyberchad_coordinator.record_spontaneous_fired"), \
             patch("common.cyberchad_coordinator.pick_voice_length_profile", return_value={"prompt_hint": "short", "max_words": 20, "max_chars": 200}), \
             patch("common.cyberchad_coordinator.trim_sniper_voice_text", side_effect=lambda t, **kw: t), \
             patch("common.persona_memory.record_recent_persona_output"), \
             patch("common.persona_sanitizer.sanitize_persona_output", return_value=("test roast line", "ok")), \
             patch("ai_manager.build_cyberchad_context", AsyncMock(return_value="ctx")), \
             patch("ai_manager.parse_cyberchad_response", return_value={"reply": True, "text": "test roast line"}), \
             patch("ai_manager._record_cyberchad_output"), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"ogg" * 20, {}))):
            await post_helpers.execute_auto_roast("b", stream="ru")
    finally:
        if old_board_b is None:
            post_helpers.board_data.pop("b", None)
        else:
            post_helpers.board_data["b"] = old_board_b

    mock_stream_users.assert_awaited_once_with("b", "ru")
    mock_enqueue.assert_awaited_once()
    enqueued_payload = mock_enqueue.await_args.args[1]
    assert enqueued_payload["recipients"] == {2}
