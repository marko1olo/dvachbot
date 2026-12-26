import pytest
import time
import os
import json
import asyncio
from unittest.mock import AsyncMock, patch, MagicMock

import main


@pytest.mark.asyncio
async def test_auto_summary_state_persistence(tmp_path):
    """Test that auto-summary state persists across calls and restarts."""
    test_state_file = str(tmp_path / "test_auto_summary_state.json")
    with patch.object(main, "_AUTO_SUMMARY_STATE_FILE", test_state_file):
        # Initial empty state
        assert main._get_last_auto_summary_time("b") == 0.0

        # Set time
        now_ts = time.time()
        main._set_last_auto_summary_time("b", now_ts)
        assert main._get_last_auto_summary_time("b") == now_ts

        # Load fresh from file
        loaded = main._load_auto_summary_state()
        assert loaded.get("b") == now_ts


@pytest.mark.asyncio
async def test_check_board_inactivity_cooldown():
    """Test that auto-summary refuses to run if 8h cooldown has not elapsed."""
    now_ts = time.time()
    last_summary_ts = now_ts - (4 * 3600)  # only 4 hours ago

    can_run, reason = await main._check_board_inactivity_for_auto_summary("b", last_summary_ts)
    assert can_run is False
    assert "cooldown_active" in reason


@pytest.mark.asyncio
async def test_check_board_inactivity_active_chat():
    """Test that auto-summary refuses to interrupt when chat is currently active."""
    now_ts = time.time()
    last_summary_ts = now_ts - (10 * 3600)  # 10 hours ago (cooldown ok)

    # Populate messages_storage with recent active posts (< 30m ago)
    test_storage = {}
    for i in range(15):
        test_storage[i] = {
            "board_id": "b",
            "author_id": 12345,
            "timestamp": now_ts - (i * 60),  # posts in the last 15 minutes
            "content": {"text": f"Active chatting message {i}"}
        }

    with patch.object(main, "messages_storage", test_storage):
        can_run, reason = await main._check_board_inactivity_for_auto_summary("b", last_summary_ts)
        assert can_run is False
        assert "chat_currently_active" in reason


@pytest.mark.asyncio
async def test_check_board_inactivity_insufficient_content():
    """Test that auto-summary skips if chat has too few new messages to summarize."""
    now_ts = time.time()
    last_summary_ts = now_ts - (10 * 3600)  # 10 hours ago

    # Quiet chat (last post 2 hours ago), but only 2 messages total
    test_storage = {
        1: {
            "board_id": "b",
            "author_id": 12345,
            "timestamp": now_ts - 7200,
            "content": {"text": "Hello"}
        },
        2: {
            "board_id": "b",
            "author_id": 12345,
            "timestamp": now_ts - 7000,
            "content": {"text": "Bye"}
        }
    }

    with patch.object(main, "messages_storage", test_storage):
        can_run, reason = await main._check_board_inactivity_for_auto_summary("b", last_summary_ts)
        assert can_run is False
        assert "insufficient_new_content" in reason


@pytest.mark.asyncio
async def test_check_board_inactivity_quiet_window_confirmed():
    """Test that auto-summary triggers when chat has been quiet >= 30m and has >= 10 posts."""
    now_ts = 1700046000.0  # 11:00 UTC / 14:00 MSK (outside quiet hours 00:00-09:00 MSK)
    last_summary_ts = now_ts - (9 * 3600)  # 9 hours ago

    # Last post 45 minutes ago, and 12 text posts accumulated in the last 9 hours
    test_storage = {}
    for i in range(12):
        test_storage[i] = {
            "board_id": "b",
            "author_id": 1000 + i,
            "timestamp": now_ts - 2700 - (i * 300),  # starts at 45m ago and goes back
            "content": {"text": f"Meaningful discussion point #{i} regarding the topic"}
        }

    with patch.object(main, "messages_storage", test_storage), \
         patch("time.time", return_value=now_ts):
        can_run, reason = await main._check_board_inactivity_for_auto_summary("b", last_summary_ts)
        assert can_run is True
        assert "quiet_window_confirmed" in reason


@pytest.mark.asyncio
async def test_motivation_worker_no_longer_requires_high_activity():
    """Test that _board_motivation_worker sends invite when active users are present without being blocked by activity < 10."""
    fixed_now = 1700046000.0  # 11:00 UTC / 14:00 MSK (active daytime)

    # Board has active users but 0 recent activity (quiet board that needs invites)
    test_board_data = {
        "b": {
            "users": {
                "active": {111, 222},
                "banned": set()
            }
        }
    }

    send_mock = AsyncMock()

    with patch.object(main, "board_data", test_board_data), \
         patch("time.time", return_value=fixed_now), \
         patch.object(main, "_get_last_motivation_time", return_value=fixed_now - (13 * 3600)), \
         patch.object(main, "_get_last_global_motivation_time", return_value=0.0), \
         patch.object(main, "_set_last_motivation_time") as set_time_mock, \
         patch.object(main, "_send_motivation_message", send_mock), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):

        try:
            await main._board_motivation_worker("b")
        except asyncio.CancelledError:
            pass

        # Verify that _send_motivation_message was called despite 0 activity
        assert send_mock.called
        assert set_time_mock.called


@pytest.mark.asyncio
async def test_board_motivation_eligibility():
    """Verify that only core active boards or boards with >= 15 posts are eligible."""
    assert await main._is_board_eligible_for_motivation("b") is True
    assert await main._is_board_eligible_for_motivation("sex") is True
    assert await main._is_board_eligible_for_motivation("thread") is True
    assert await main._is_board_eligible_for_motivation("test") is False
    assert await main._is_board_eligible_for_motivation("bunker") is False

    # Mock aiosqlite connection returned by get_pool()
    mock_cursor = AsyncMock()
    mock_cursor.fetchone = AsyncMock(return_value=[5])
    mock_cursor.__aenter__.return_value = mock_cursor
    mock_cursor.__aexit__.return_value = None

    mock_db = AsyncMock()
    mock_db.execute = MagicMock(return_value=mock_cursor)

    with patch("common.db_pool.get_pool", return_value=mock_db):
        # 5 posts < 15 -> False
        assert await main._is_board_eligible_for_motivation("x") is False

        # 20 posts >= 15 -> True
        mock_cursor.fetchone = AsyncMock(return_value=[20])
        assert await main._is_board_eligible_for_motivation("x") is True


def test_invite_image_branding_zero_2ch():
    """Verify that invite image slogans, watermarks and captions contain zero '2ch' or 'двач' references."""
    import re
    from invite_image_generator import IMAGE_SLOGANS, AUTO_POST_COMPANION_TEXTS

    for i, slogan in enumerate(IMAGE_SLOGANS):
        for k, v in slogan.items():
            assert not re.search(r'2ch|двач', v, re.IGNORECASE), f"Found 2ch/двач in slogan {i} [{k}]: {v}"

    for i, caption in enumerate(AUTO_POST_COMPANION_TEXTS):
        assert not re.search(r'2ch|двач', caption, re.IGNORECASE), f"Found 2ch/двач in caption {i}: {caption}"


@pytest.mark.asyncio
async def test_broadcaster_delivers_from_file_path(tmp_path):
    """Verify that broadcaster loads image from disk file_path if file_id is missing and image_bytes is not bytes."""
    from broadcaster import MessageBroadcaster
    from shared_state import BroadcastConfig

    test_file = tmp_path / "test_invite.jpg"
    test_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 100) # Fake JPEG header

    bot_mock = AsyncMock()
    photo_res = AsyncMock()
    photo_res.photo = [AsyncMock(file_id="new_cached_fid_123")]
    bot_mock.send_photo = AsyncMock(return_value=photo_res)
    bot_mock.id = 999999

    content = {
        "type": "photo",
        "file_id": None,
        "image_bytes": "<бинарные данные: 104 байт>", # String as in DB
        "file_path": str(test_file),
        "caption": "Test invite caption",
        "text": "Test invite caption",
        "header": ""
    }

    config = BroadcastConfig(
        bot_instance=bot_mock,
        board_id="b",
        recipients={111222},
        content=content
    )

    broadcaster = MessageBroadcaster(config)
    broadcaster.users_settings = {}
    broadcaster.common_formatted_body = "Test invite caption"
    res = await broadcaster._send_one(111222, 10)

    # Broadcaster should call send_photo with BufferedInputFile read from file_path
    assert bot_mock.send_photo.called
    kwargs = bot_mock.send_photo.call_args[1]
    assert "Test invite caption" in kwargs.get("caption", "")
    assert hasattr(kwargs.get("photo"), "read")  # BufferedInputFile

    # And file_id should be cached in content
    assert content.get("file_id") == "new_cached_fid_123"


def test_get_random_auto_invite_content_multilang():
    from invite_image_generator import (
        get_random_auto_invite_content,
        IMAGE_SLOGANS,
        AUTO_POST_COMPANION_TEXTS,
        AUTO_POST_COMPANION_TEXTS_EN,
        AUTO_POST_COMPANION_TEXTS_JP,
    )
    pools = {
        "ru": AUTO_POST_COMPANION_TEXTS,
        "en": AUTO_POST_COMPANION_TEXTS_EN,
        "jp": AUTO_POST_COMPANION_TEXTS_JP,
    }
    for stream, expected_pool in pools.items():
        slogan, caption = get_random_auto_invite_content(board_id="sex", bot_username="@dvach_sex_chatbot", stream=stream)
        assert slogan in IMAGE_SLOGANS
        assert len(caption) > 30
        assert "@dvach_chatbot" not in caption and "@tgchan_chatbot" not in caption
        assert "2ch" not in caption.lower() and "двач" not in caption.lower()
        assert caption.replace("@dvach_sex_chatbot", "@dvach_chatbot") in expected_pool or caption in expected_pool


@pytest.mark.asyncio
async def test_stats_broadcaster_and_market_event_attach_banners_and_keyboards(isolated_test_db):
    import stats_manager
    import market_event

    # 1. stats_manager.board_statistics_broadcaster
    stats_enqueued = []

    async def _fake_stats_enqueue(bid, item):
        stats_enqueued.append((bid, item))

    sleep_s = 0

    async def _stats_sleep(_sec):
        nonlocal sleep_s
        sleep_s += 1
        if sleep_s >= 3:
            raise asyncio.CancelledError

    with patch.object(stats_manager, "BOARDS", ["b"]), \
         patch.object(stats_manager, "BOARD_CONFIG", {"b": {"name": "/b/", "username": "@dvach_chatbot"}}), \
         patch.object(stats_manager, "board_data", {"b": {"users": {"active": {11}, "banned": set()}, "board_post_count": 5}}), \
         patch.object(stats_manager, "GLOBAL_BOTS", {"b": MagicMock(id=77)}), \
         patch.object(stats_manager, "ENABLE_MULTILANG", False), \
         patch.object(stats_manager, "messages_storage", {}), \
         patch.object(stats_manager, "get_board_activity_last_hours", new=AsyncMock(return_value=120)), \
         patch.object(stats_manager, "get_banner_delivery_payload_async", new=AsyncMock(return_value=("stats_art.jpg", "fid_stats", None))), \
         patch.object(stats_manager, "create_post", new=AsyncMock(return_value=333)), \
         patch.object(stats_manager, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(stats_manager, "update_post_content", new=AsyncMock()), \
         patch.object(stats_manager, "enqueue_board_message", side_effect=_fake_stats_enqueue), \
         patch("asyncio.sleep", side_effect=_stats_sleep):
        try:
            await stats_manager.board_statistics_broadcaster()
        except asyncio.CancelledError:
            pass

    assert len(stats_enqueued) == 1
    assert stats_enqueued[0][1]["content"]["banner_filename"] == "stats_art.jpg"
    assert stats_enqueued[0][1]["content"]["type"] == "photo"
    stats_cbs = {b.callback_data for r in stats_enqueued[0][1]["keyboard"].inline_keyboard for b in r}
    assert {"help:ai", "menu_main"}.issubset(stats_cbs)

    # 2. market_event.market_event_generator (on isolated_test_db)
    db = isolated_test_db
    now_ts = time.time()
    for i in range(65):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', 901, '{\"text\":\"p\"}', ?, 0)",
            (now_ts - i,),
        )
    await db.commit()

    market_enqueued = []

    async def _fake_market_enqueue(bid, item):
        market_enqueued.append((bid, item))

    with patch.object(market_event, "BOARDS", ["b"]), \
         patch.object(market_event, "board_data", {"b": {"users": {"active": {11}, "banned": set()}}}), \
         patch.object(market_event, "messages_storage", {}), \
         patch.object(market_event, "post_to_messages", {}), \
         patch.object(market_event, "restore_market_state_from_db", new=AsyncMock()), \
         patch.object(market_event, "summarize_text_with_hf", new=AsyncMock(return_value="")), \
         patch.object(market_event, "enqueue_board_message", side_effect=_fake_market_enqueue), \
         patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)), \
         patch("common.database.create_post", new=AsyncMock(return_value=444)), \
         patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("mkt.jpg", "fid_mkt", None))), \
         patch("shared_state.GLOBAL_BOTS", {"b": MagicMock(id=77)}), \
         patch("event_push_engine.push_market_event", new=AsyncMock()), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
        try:
            await market_event.market_event_generator()
        except asyncio.CancelledError:
            pass

    assert len(market_enqueued) == 1
    assert market_enqueued[0][1]["content"]["banner_filename"] == "mkt.jpg"
    mkt_cbs = {b.callback_data for r in market_enqueued[0][1]["keyboard"].inline_keyboard for b in r}
    assert {"prof_shop", "help:darknet"}.issubset(mkt_cbs)


@pytest.mark.asyncio
async def test_broadcaster_split_caption_moves_keyboard_to_text():
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from broadcaster import MessageBroadcaster
    from shared_state import BroadcastConfig

    bot_mock = AsyncMock()
    bot_mock.id = 12345
    photo_res = MagicMock(message_id=501, photo=[MagicMock(file_id="healed_fid_1")])
    bot_mock.send_photo = AsyncMock(return_value=photo_res)
    bot_mock.send_message = AsyncMock(return_value=MagicMock(message_id=502))

    long_text = "А" * 1150
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔥 Go", callback_data="menu_main")]])
    content = {"type": "photo", "file_id": "fid_init", "caption": long_text, "text": long_text, "header": ""}
    config = BroadcastConfig(bot_instance=bot_mock, board_id="b", recipients={777111}, content=content, keyboard=kb)

    broadcaster = MessageBroadcaster(config)
    broadcaster.users_settings = {}
    broadcaster.common_formatted_body = long_text
    await broadcaster._send_one(777111, 10)

    bot_mock.send_photo.assert_awaited_once()
    assert "reply_markup" not in bot_mock.send_photo.call_args.kwargs
    bot_mock.send_message.assert_awaited()
    assert bot_mock.send_message.call_args_list[-1].kwargs.get("reply_markup") == kb


