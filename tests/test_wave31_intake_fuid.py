# -*- coding: utf-8 -*-
"""Wave 31 tests: file_unique_id and thumbnail metadata preservation on intake in handlers/message_router.py."""

import asyncio
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import handlers.message_router as mr
from common import spam_filter as sf


def _close_spawned_coro(coro, *args, **kwargs):
    if asyncio.iscoroutine(coro):
        coro.close()
    return MagicMock()


def _make_base_message(content_type: str, user_id: int = 505051, chat_id: int = 505051, **attrs):
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=user_id, is_bot=False)
    msg.chat = SimpleNamespace(id=chat_id, type="private")
    msg.message_id = 777
    msg.content_type = content_type
    msg.media_group_id = None
    msg.text = None
    msg.caption = None
    msg.html_text = None
    msg.reply_to_message = None
    msg.forward_origin = None
    msg.forward_from = None
    msg.forward_from_chat = None
    msg.forward_sender_name = None
    msg.forward_date = None
    msg.date = datetime.now(UTC)
    msg.bot = AsyncMock(id=999001)
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()
    msg.photo = None
    msg.video = None
    msg.animation = None
    msg.document = None
    msg.audio = None
    msg.voice = None
    msg.video_note = None
    msg.sticker = None
    for k, v in attrs.items():
        setattr(msg, k, v)
    return msg


def _setup_board(board_id: str = "b", user_id: int = 505051):
    sf.clear_in_memory_shadow_mutes(user_id)
    mr.board_data.setdefault(board_id, {})
    b = mr.board_data[board_id]
    b.setdefault("users", {"active": set(), "banned": set()})["active"].add(user_id)
    b.setdefault("users", {"active": set(), "banned": set()})["banned"].discard(user_id)
    b.setdefault("mutes", {}).pop(user_id, None)
    b.setdefault("shadow_mutes", {}).pop(user_id, None)
    b.setdefault("user_settings", {})[user_id] = {
        "nsfw": False,
        "hide": set(),
        "disable_ai_roasts": False,
        "hide_ai_slop": False,
        "shadow_gif": False,
        "shadow_sticker": False,
        "shadow_media": False,
        "lie_media": False,
        "is_isolated": False,
        "isolation_last_toggle": 0.0,
    }


def test_extract_media_unique_meta_variants_and_json_safety():
    # Photo with multiple sizes -> photo[0] is thumb, photo[-1] is main
    p_small = SimpleNamespace(file_id="ph_sm_fid", file_unique_id="ph_sm_fuid")
    p_big = SimpleNamespace(file_id="ph_lg_fid", file_unique_id=" ph_lg_fuid ")
    msg_photo = SimpleNamespace(photo=[p_small, p_big])
    meta_photo = mr._extract_media_unique_meta(msg_photo, "photo", p_big)
    assert meta_photo == {
        "file_unique_id": "ph_lg_fuid",
        "thumbnail_file_id": "ph_sm_fid",
        "thumbnail_file_unique_id": "ph_sm_fuid",
    }

    # Single-size photo -> no duplicate thumbnail fields
    msg_photo_1 = SimpleNamespace(photo=[p_big])
    assert mr._extract_media_unique_meta(msg_photo_1, "photo", p_big) == {
        "file_unique_id": "ph_lg_fuid"
    }

    # Video with legacy .thumb attribute
    thumb = SimpleNamespace(file_id="vid_th_fid", file_unique_id="vid_th_fuid")
    vid = SimpleNamespace(file_id="vid_fid", file_unique_id="vid_fuid", thumbnail=None, thumb=thumb)
    assert mr._extract_media_unique_meta(SimpleNamespace(), "video", vid) == {
        "file_unique_id": "vid_fuid",
        "thumbnail_file_id": "vid_th_fid",
        "thumbnail_file_unique_id": "vid_th_fuid",
    }

    # Non-string / MagicMock attributes must be ignored so json.dumps never fails
    mock_obj = MagicMock()
    mock_obj.file_id = "mock_fid"
    mock_obj.thumbnail = MagicMock()
    assert mr._extract_media_unique_meta(SimpleNamespace(), "document", mock_obj) == {}
    assert json.dumps(meta_photo)


def test_build_shadow_echo_content_preserves_fuid_and_thumb():
    thumb = SimpleNamespace(file_id="v_th_fid", file_unique_id="v_th_fuid")
    msg_video = _make_base_message(
        "video",
        caption="hi",
        html_text="<b>hi</b>",
        video=SimpleNamespace(
            file_id="v_fid",
            file_unique_id="v_fuid",
            thumbnail=thumb,
            file_name="clip.mp4",
            mime_type="video/mp4",
        ),
    )
    sc_vid = mr._build_shadow_echo_content(msg_video)
    assert sc_vid["file_id"] == "v_fid"
    assert sc_vid["file_unique_id"] == "v_fuid"
    assert sc_vid["thumbnail_file_id"] == "v_th_fid"
    assert sc_vid["thumbnail_file_unique_id"] == "v_th_fuid"
    assert json.loads(json.dumps(sc_vid))["file_unique_id"] == "v_fuid"

    st_thumb = SimpleNamespace(file_id="st_th_fid", file_unique_id="st_th_fuid")
    msg_sticker = _make_base_message(
        "sticker",
        sticker=SimpleNamespace(file_id="st_fid", file_unique_id="st_fuid", thumbnail=st_thumb, emoji="😀"),
    )
    sc_st = mr._build_shadow_echo_content(msg_sticker)
    assert sc_st["file_unique_id"] == "st_fuid"
    assert sc_st["thumbnail_file_id"] == "st_th_fid"
    assert sc_st["thumbnail_file_unique_id"] == "st_th_fuid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "media_type,use_thumb",
    [
        ("photo", True),
        ("video", True),
        ("animation", True),
        ("document", True),
        ("audio", True),
        ("voice", False),
        ("video_note", True),
        ("sticker", True),
    ],
)
async def test_handle_message_persists_fuid_for_all_media_types(isolated_test_db, media_type, use_thumb):
    user_id = 505051
    _setup_board("b", user_id)
    fid = f"{media_type}_fid_w31"
    fuid = f"{media_type}_fuid_w31"
    tfid = f"{media_type}_tfid_w31"
    tfuid = f"{media_type}_tfuid_w31"

    attrs = {}
    if media_type == "photo":
        attrs["photo"] = [
            SimpleNamespace(file_id=tfid, file_unique_id=tfuid),
            SimpleNamespace(file_id=fid, file_unique_id=fuid),
        ]
    else:
        thumb = SimpleNamespace(file_id=tfid, file_unique_id=tfuid) if use_thumb else None
        attrs[media_type] = SimpleNamespace(
            file_id=fid,
            file_unique_id=fuid,
            thumbnail=thumb,
            thumb=None,
            file_name=f"file.{media_type}" if media_type in ("document", "audio") else None,
            mime_type="application/octet-stream" if media_type == "document" else None,
            emoji="🔥" if media_type == "sticker" else None,
            duration=5 if media_type in ("voice", "video_note", "audio", "video") else None,
            file_size=1024,
        )
    msg = _make_base_message(media_type, user_id=user_id, **attrs)
    captured = {}

    async def fake_process_new_post(params):
        captured["content"] = dict(params.content)
        return 700001

    with patch("handlers.message_router.is_admin", return_value=False), \
         patch("handlers.message_router._is_user_shadow_muted_early", new=AsyncMock(return_value=False)), \
         patch("handlers.message_router.check_spam", new=AsyncMock(return_value=True)), \
         patch("common.database.get_shadow_mute_info", new=AsyncMock(return_value={"is_muted": False})), \
         patch("common.database.register_media_repost", new=AsyncMock(return_value=1)) as mock_repost, \
         patch("handlers.message_router.process_new_post", side_effect=fake_process_new_post), \
         patch("common.lottie_guard.is_sticker_safe", new=AsyncMock(return_value=(True, "ok"))), \
         patch("handlers.message_router.spawn_task", side_effect=_close_spawned_coro), \
         patch("anchor_bot.anchor_tick", return_value=False):
        await mr.handle_message(msg, board_id="b", stream="ru")

    content = captured["content"]
    assert content["file_id"] == fid
    assert content["file_unique_id"] == fuid
    if use_thumb:
        assert content["thumbnail_file_id"] == tfid
        assert content["thumbnail_file_unique_id"] == tfuid
    else:
        assert "thumbnail_file_id" not in content
        assert "thumbnail_file_unique_id" not in content
    assert json.loads(json.dumps(content))["file_unique_id"] == fuid
    assert mock_repost.call_count == 2  # pre-insert + post_num backfill

    # Confirm tagging_worker gap SQL extracts file_unique_id + thumbnail_file_id from this exact content JSON
    db = isolated_test_db
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', ?, ?, ?)",
        (700001, user_id, time.time(), json.dumps(content)),
    )
    await db.commit()
    async with db.execute(
        "SELECT json_extract(content, '$.file_id'), json_extract(content, '$.file_unique_id'), "
        "COALESCE(json_extract(content, '$.thumbnail_file_id'), json_extract(content, '$.thumb_id')) "
        "FROM Posts WHERE post_num = ?",
        (700001,),
    ) as cur:
        row = await cur.fetchone()
    assert row[0] == fid
    assert row[1] == fuid
    assert row[2] == (tfid if use_thumb else None)

    # Confirm site_tgach._process_single_media still works cleanly with the new keys
    from site_tgach.main import _process_single_media
    site_content = dict(content)
    _process_single_media(site_content)
    assert "files" in site_content and site_content["files"]
    assert site_content["files"][0]["original_file_id"] == fid
    if use_thumb:
        assert site_content["files"][0]["thumbnail_file_id"] == tfid


@pytest.mark.asyncio
async def test_handle_message_multi_reply_persists_fuid_only_on_attached_media_post(isolated_test_db):
    user_id = 505052
    _setup_board("b", user_id)
    msg = _make_base_message(
        "photo",
        user_id=user_id,
        caption=">>100 first >>101 second",
        html_text=">>100 first >>101 second",
        photo=[
            SimpleNamespace(file_id="mr_tfid", file_unique_id="mr_tfuid"),
            SimpleNamespace(file_id="mr_fid", file_unique_id="mr_fuid"),
        ],
    )
    captured = []

    async def fake_process_new_post(params):
        captured.append((params.reply_to_post, dict(params.content)))
        return 700100 + len(captured)

    with patch("handlers.message_router.is_admin", return_value=False), \
         patch("handlers.message_router._is_user_shadow_muted_early", new=AsyncMock(return_value=False)), \
         patch("handlers.message_router.check_spam", new=AsyncMock(return_value=True)), \
         patch("common.database.get_shadow_mute_info", new=AsyncMock(return_value={"is_muted": False})), \
         patch("handlers.message_router.get_post_by_num", new=AsyncMock(return_value={"post_num": 100})), \
         patch("handlers.message_router.build_quick_quote_info", new=AsyncMock(return_value=None)), \
         patch("common.database.register_media_repost", new=AsyncMock(return_value=1)), \
         patch("handlers.message_router.process_new_post", side_effect=fake_process_new_post), \
         patch("handlers.message_router.spawn_task", side_effect=_close_spawned_coro), \
         patch("handlers.message_router.asyncio.sleep", new=AsyncMock()), \
         patch("anchor_bot.anchor_tick", return_value=False):
        await mr.handle_message(msg, board_id="b", stream="ru")

    assert len(captured) == 2
    first_reply, first_content = captured[0]
    second_reply, second_content = captured[1]
    assert first_reply == 100
    assert first_content["file_id"] == "mr_fid"
    assert first_content["file_unique_id"] == "mr_fuid"
    assert first_content["thumbnail_file_id"] == "mr_tfid"
    assert first_content["thumbnail_file_unique_id"] == "mr_tfuid"
    assert second_reply == 101
    assert second_content["type"] == "text"
    assert "file_unique_id" not in second_content


@pytest.mark.asyncio
async def test_handle_message_repost_spam_shadow_preserves_fuid():
    user_id = 505053
    _setup_board("b", user_id)
    msg = _make_base_message(
        "video",
        user_id=user_id,
        caption="spam",
        video=SimpleNamespace(
            file_id="rp_fid",
            file_unique_id="rp_fuid",
            thumbnail=SimpleNamespace(file_id="rp_tfid", file_unique_id="rp_tfuid"),
        ),
    )
    captured = {}

    async def fake_shadow(ctx):
        captured["content"] = dict(ctx.content)

    with patch("handlers.message_router.is_admin", return_value=False), \
         patch("handlers.message_router._is_user_shadow_muted_early", new=AsyncMock(return_value=False)), \
         patch("common.spam_filter.is_repost_from_public", return_value=True), \
         patch("common.spam_filter.check_repost_spam_async", new=AsyncMock(return_value=(True, "spam", time.time() + 120))), \
         patch("handlers.message_router.process_shadow_reject", side_effect=fake_shadow), \
         patch("handlers.message_router.spawn_task", side_effect=_close_spawned_coro):
        await mr.handle_message(msg, board_id="b", stream="ru")

    assert captured["content"]["file_id"] == "rp_fid"
    assert captured["content"]["file_unique_id"] == "rp_fuid"
    assert captured["content"]["thumbnail_file_id"] == "rp_tfid"
    assert captured["content"]["thumbnail_file_unique_id"] == "rp_tfuid"


@pytest.mark.asyncio
async def test_handle_media_group_init_retains_fuid_and_thumb_on_raw_messages():
    user_id = 505054
    chat_id = 605054
    mg_id = "mg_w31_keep_fuid"
    _setup_board("b", user_id)
    mg_key = mr._media_group_state_key(chat_id, mg_id)
    mr.current_media_groups.pop(mg_key, None)

    thumb = SimpleNamespace(file_id="mg_tfid", file_unique_id="mg_tfuid")
    msg = _make_base_message(
        "video",
        user_id=user_id,
        chat_id=chat_id,
        media_group_id=mg_id,
        video=SimpleNamespace(file_id="mg_fid", file_unique_id="mg_fuid", thumbnail=thumb),
    )

    try:
        with patch("handlers.message_router.is_admin", return_value=False), \
             patch("common.database.get_shadow_mute_info", new=AsyncMock(return_value={"is_muted": False})), \
             patch("common.spam_filter.get_user_total_posts", new=AsyncMock(return_value=10)), \
             patch("common.spam_filter.check_flood", return_value=(False, "")), \
             patch("extreme_defense_engine.lookup_cached_media_verdict", new=AsyncMock(return_value={"is_extreme": False})), \
             patch("handlers.message_router.spawn_task", side_effect=_close_spawned_coro):
            await mr.handle_media_group_init(msg, board_id="b", stream="ru")

        group = mr.current_media_groups.get(mg_key)
        assert group is not None
        assert len(group["raw_messages"]) == 1
        queued = group["raw_messages"][0]
        assert queued.video.file_unique_id == "mg_fuid"
        assert queued.video.thumbnail.file_unique_id == "mg_tfuid"
    finally:
        mr.current_media_groups.pop(mg_key, None)
