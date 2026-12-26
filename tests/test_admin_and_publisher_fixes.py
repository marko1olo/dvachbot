# -*- coding: utf-8 -*-
"""
tests/test_admin_and_publisher_fixes.py
Targeted verification tests for:
1. InaccessibleMessage crash resolution in admin_manager.py
2. Dead chat / dummy ID (1, 10, 7001, 7010) purge on TelegramBadRequest (chat not found)
   in periodic_publisher.py
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from aiogram import Bot, types
from aiogram.types import InaccessibleMessage, Message, Chat, User
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

import admin_manager
import periodic_publisher
from shared_state import board_data, storage_lock, weekly_active_users
from common.database import get_pool, add_or_activate_user


@pytest.mark.asyncio
async def test_admin_manager_snitch_inaccessible_message(isolated_test_db):
    """
    Verify handle_snitch_callback does not crash with AttributeError
    when callback.message is an InaccessibleMessage without .text or .html_text.
    """
    target_id = 99901
    board_id = "b"
    admin_id = 123456

    # Seed target user
    await add_or_activate_user(target_id, board_id)

    # InaccessibleMessage object in aiogram 3.x
    dummy_chat = Chat(id=admin_id, type="private")
    inaccessible_msg = InaccessibleMessage(chat=dummy_chat, message_id=555, date=0)

    # Verify our assumption: InaccessibleMessage has no .text attribute
    assert not hasattr(inaccessible_msg, "text")
    assert not hasattr(inaccessible_msg, "html_text")
    assert not isinstance(inaccessible_msg, types.Message)

    # Mock callback query with InaccessibleMessage
    callback = MagicMock(spec=types.CallbackQuery)
    callback.data = f"snitch:pardon:{target_id}:{board_id}:100"
    callback.from_user = User(id=admin_id, is_bot=False, first_name="Admin", username="admin_mod")
    callback.message = inaccessible_msg
    callback.bot = AsyncMock(spec=Bot)
    callback.answer = AsyncMock()

    # Admin authorization and safe_callback_answer mock
    with patch("bot_helpers.is_admin", return_value=True), \
         patch("admin_manager.safe_callback_answer", new_callable=AsyncMock) as mock_safe_answer:

        # Should NOT raise AttributeError: 'InaccessibleMessage' object has no attribute 'text'
        await admin_manager.handle_snitch_callback(callback)

        # safe_callback_answer was successfully called with feedback
        mock_safe_answer.assert_called_once()
        args, kwargs = mock_safe_answer.call_args
        assert "оправдан" in args[1] or "Действие выполнено" in args[1]


@pytest.mark.asyncio
async def test_admin_manager_snitch_accessible_message(isolated_test_db):
    """
    Verify handle_snitch_callback correctly updates text when message is a normal types.Message.
    """
    target_id = 99902
    board_id = "b"
    admin_id = 123456

    await add_or_activate_user(target_id, board_id)

    dummy_chat = Chat(id=admin_id, type="private")
    accessible_msg = MagicMock(spec=types.Message)
    accessible_msg.chat = dummy_chat
    accessible_msg.message_id = 556
    accessible_msg.html_text = "<b>Нарушитель замечен!</b>\n<i>Выберите действие одной кнопкой:</i>"
    accessible_msg.text = "Нарушитель замечен!\nВыберите действие одной кнопкой:"
    accessible_msg.edit_text = AsyncMock()

    callback = MagicMock(spec=types.CallbackQuery)
    callback.data = f"snitch:mute:{target_id}:{board_id}:101"
    callback.from_user = User(id=admin_id, is_bot=False, first_name="Admin", username="admin_mod")
    callback.message = accessible_msg
    callback.bot = AsyncMock(spec=Bot)
    callback.answer = AsyncMock()

    with patch("bot_helpers.is_admin", return_value=True), \
         patch("admin_manager.safe_callback_answer", new_callable=AsyncMock) as mock_safe_answer:

        await admin_manager.handle_snitch_callback(callback)

        accessible_msg.edit_text.assert_called_once()
        edited_text = accessible_msg.edit_text.call_args[0][0]
        assert "Решение принято:</b> Подтвердил мут 24ч" in edited_text
        assert "@admin_mod" in edited_text
        mock_safe_answer.assert_called_once()


@pytest.mark.asyncio
async def test_admin_manager_cancel_inaccessible_message(isolated_test_db):
    """
    Verify on_admin_action 'cancel' does not crash if message is InaccessibleMessage.
    """
    dummy_chat = Chat(id=123, type="private")
    inaccessible_msg = InaccessibleMessage(chat=dummy_chat, message_id=557, date=0)

    callback = MagicMock(spec=types.CallbackQuery)
    callback.data = "admin_action:cancel"
    callback.message = inaccessible_msg
    callback.answer = AsyncMock()

    await admin_manager.on_admin_action(callback)
    callback.answer.assert_called_with("Отменено")


@pytest.mark.asyncio
async def test_send_media_group_resilient_error_handling():
    """
    Verify _send_media_group_resilient returns:
    - 'CHAT_NOT_FOUND' on TelegramBadRequest with 'chat not found'
    - 'FORBIDDEN' on TelegramForbiddenError
    - None on generic TelegramBadRequest
    """
    bot = AsyncMock(spec=Bot)

    # 1. Chat not found
    bot.send_media_group.side_effect = TelegramBadRequest(
        method="sendMediaGroup",
        message="Bad Request: chat not found"
    )
    result = await periodic_publisher._send_media_group_resilient(bot, 7001, [], attempts=1)
    assert result == "CHAT_NOT_FOUND"

    # 2. Forbidden (bot blocked)
    bot.send_media_group.side_effect = TelegramForbiddenError(
        method="sendMediaGroup",
        message="Forbidden: bot was blocked by the user"
    )
    result = await periodic_publisher._send_media_group_resilient(bot, 7001, [], attempts=1)
    assert result == "FORBIDDEN"

    # 3. Other generic bad request
    bot.send_media_group.side_effect = TelegramBadRequest(
        method="sendMediaGroup",
        message="Bad Request: message too long"
    )
    result = await periodic_publisher._send_media_group_resilient(bot, 7001, [], attempts=1)
    assert result is None


@pytest.mark.asyncio
async def test_broadcast_purges_dead_chat_and_dummy_ids(isolated_test_db):
    """
    Verify that when sending to dummy IDs (1, 10, 7001, 7010) that return 'chat not found',
    they are immediately purged from board_data['b']['users']['active'],
    weekly_active_users, and the SQLite Users table.
    """
    dummy_ids = [1, 10, 7001, 7010]
    live_id = 88888

    # Populate RAM state
    async with storage_lock:
        board_data['b']['users']['active'] = set(dummy_ids + [live_id])
        weekly_active_users['b'] = set(dummy_ids + [live_id])

    # Populate DB state
    for uid in dummy_ids + [live_id]:
        await add_or_activate_user(uid, 'b')

    # Verify initial DB state
    db = await get_pool()
    async with db.execute("SELECT user_id FROM Users WHERE board_id = 'b'") as cursor:
        rows = await cursor.fetchall()
        user_ids_in_db = {r[0] for r in rows}
    for uid in dummy_ids + [live_id]:
        assert uid in user_ids_in_db

    # Mock bot
    bot = AsyncMock(spec=Bot)

    async def mock_send_media_group(chat_id, media, **kwargs):
        assert kwargs.get("disable_notification") is True
        if chat_id in dummy_ids:
            raise TelegramBadRequest(method="sendMediaGroup", message="Bad Request: chat not found")
        # Live user returns dummy sent messages
        msg = MagicMock(spec=types.Message)
        msg.photo = [MagicMock(file_id="photo_123")]
        return [msg]

    bot.send_media_group.side_effect = mock_send_media_group

    uploaded_file_ids = [["file_id_part1", "file_id_part2"]]
    recipients = periodic_publisher._snapshot_active_users(lambda: board_data['b']['users']['active'])
    assert set(recipients) == set(dummy_ids + [live_id])

    with patch("periodic_publisher.BROADCAST_DELAY_BETWEEN_GROUPS", 0), \
         patch("periodic_publisher.BROADCAST_DELAY_BETWEEN_USERS", 0):
        delivered, failed = await periodic_publisher._broadcast_to_users(bot, recipients, uploaded_file_ids)

    assert delivered == 1
    assert failed == 4

    # 1. Verify RAM board_data active set purged
    assert board_data['b']['users']['active'] == {live_id}
    assert weekly_active_users['b'] == {live_id}

    # 2. Verify snapshot no longer contains dummy IDs
    subsequent_recipients = periodic_publisher._snapshot_active_users(lambda: board_data['b']['users']['active'])
    assert subsequent_recipients == [live_id]

    # 3. Verify SQLite DB deactivated (not deleted — preserves balance/BankDeposits)
    async with db.execute("SELECT user_id, status FROM Users WHERE board_id = 'b'") as cursor:
        rows = await cursor.fetchall()
        statuses_by_uid = {r[0]: r[1] for r in rows}

    for dummy_id in dummy_ids:
        assert statuses_by_uid.get(dummy_id) == "blocked"
    assert statuses_by_uid.get(live_id) == "active"


@pytest.mark.asyncio
async def test_broadcast_purges_forbidden_user(isolated_test_db):
    """
    Verify that TelegramForbiddenError (user blocked bot) purges user from RAM and DB identically.
    """
    blocked_id = 7002
    live_id = 99999

    async with storage_lock:
        board_data['b']['users']['active'] = {blocked_id, live_id}
        weekly_active_users['b'] = {blocked_id, live_id}

    for uid in [blocked_id, live_id]:
        await add_or_activate_user(uid, 'b')

    bot = AsyncMock(spec=Bot)

    async def mock_send_media_group(chat_id, media, **kwargs):
        assert kwargs.get("disable_notification") is True
        if chat_id == blocked_id:
            raise TelegramForbiddenError(method="sendMediaGroup", message="Forbidden: bot was blocked by the user")
        msg = MagicMock(spec=types.Message)
        msg.photo = [MagicMock(file_id="photo_999")]
        return [msg]

    bot.send_media_group.side_effect = mock_send_media_group

    with patch("periodic_publisher.BROADCAST_DELAY_BETWEEN_GROUPS", 0), \
         patch("periodic_publisher.BROADCAST_DELAY_BETWEEN_USERS", 0):
        delivered, failed = await periodic_publisher._broadcast_to_users(
            bot, [blocked_id, live_id], [["file_id_part1"]]
        )

    assert delivered == 1
    assert failed == 1
    assert board_data['b']['users']['active'] == {live_id}
    assert weekly_active_users['b'] == {live_id}

    db = await get_pool()
    async with db.execute("SELECT user_id, status FROM Users WHERE board_id = 'b'") as cursor:
        rows = await cursor.fetchall()
        statuses = {r[0]: r[1] for r in rows}
    assert statuses.get(blocked_id) == "blocked"
    assert statuses.get(live_id) == "active"


@pytest.mark.asyncio
async def test_send_stats_to_user_chat_not_found_purges_user(isolated_test_db):
    """
    Verify send_stats_to_user catches chat not found on initial send_message and purges user.
    """
    dead_id = 7010
    async with storage_lock:
        board_data['b']['users']['active'] = {dead_id}

    await add_or_activate_user(dead_id, 'b')

    bot = AsyncMock(spec=Bot)
    bot.send_message.side_effect = TelegramBadRequest(
        method="sendMessage",
        message="Bad Request: chat not found"
    )

    await periodic_publisher.send_stats_to_user(bot, dead_id)

    # User purged from RAM and DB
    assert dead_id not in board_data['b']['users']['active']

    db = await get_pool()
    async with db.execute("SELECT status FROM Users WHERE user_id = ? AND board_id = 'b'", (dead_id,)) as cursor:
        row = await cursor.fetchone()
        assert row is not None and row[0] == "blocked"


@pytest.mark.asyncio
async def test_bot_pool_get_main_bot_prefers_polled_bot_token():
    """
    MultiStreamBotPool.get_main_bot() MUST return the polled primary BOT_TOKEN bot,
    NOT an unpolled upload worker bot from UPLOAD_BOT_POOL_RU.
    """
    from common.bot_pool import MultiStreamBotPool

    with patch.dict("os.environ", {"BOT_TOKEN": "111222333:AAFakeMainToken"}, clear=False):
        pool = MultiStreamBotPool()
        upload_bot = MagicMock(spec=Bot)
        upload_bot.id = 999888777
        pool._loaded_streams.add("ru")
        pool.bots_map["ru"] = {999888777: upload_bot}
        pool._shared_bots[999888777] = upload_bot

        chosen = pool.get_main_bot()
        assert chosen is not None
        assert chosen is not upload_bot
        assert pool.is_upload_only_bot(upload_bot) is True
        assert pool.is_upload_only_bot(chosen) is False

        try:
            await chosen.session.close()
        except Exception:
            pass


@pytest.mark.asyncio
async def test_send_safety_review_upgrades_upload_bot_and_snitch_edits_photo_caption(isolated_test_db):
    """
    1. send_safety_review_to_admins upgrades an upload-only bot to polled main_bot.
    2. handle_snitch_callback edits caption (not text) on photo SafetyReview messages.
    """
    import extreme_defense_engine

    upload_bot = AsyncMock(spec=Bot)
    upload_bot.id = 999888777
    polled_main_bot = AsyncMock(spec=Bot)
    polled_main_bot.id = 111222333
    polled_main_bot.send_photo = AsyncMock()

    fake_pool = MagicMock()
    fake_pool.is_upload_only_bot.side_effect = lambda b: b is upload_bot
    fake_pool.get_main_bot.return_value = polled_main_bot

    with patch("common.bot_pool.global_bot_pool", fake_pool), \
         patch("extreme_defense_engine.get_all_admin_ids", return_value=[777001]):
        sent = await extreme_defense_engine.send_safety_review_to_admins(
            bot=upload_bot,
            image_bytes=b"\xff\xd8\xff\xe0" + b"0" * 128,
            file_id="file_test_photo",
            reason="DeepCheck test",
            details="Borderline photo",
            post_num=505,
            author_id=99903,
            board_id="b",
        )
    assert sent == 1
    assert polled_main_bot.send_photo.await_count == 1
    assert upload_bot.send_photo.await_count == 0

    # Now simulate admin clicking a button on that photo DM message
    await add_or_activate_user(99903, "b")
    photo_msg = MagicMock(spec=types.Message)
    photo_msg.chat = Chat(id=777001, type="private")
    photo_msg.message_id = 8801
    photo_msg.photo = [types.PhotoSize(file_id="f", file_unique_id="u", width=100, height=100)]
    photo_msg.text = None
    photo_msg.caption = "🛡️ SAFETY REVIEW\nМедиа скрыто под спойлером. Нажми для проверки и выбери действие:"
    photo_msg.html_text = "🛡️ <b>SAFETY REVIEW</b>\n<i>Медиа скрыто под спойлером. Нажми для проверки и выбери действие:</i>"
    photo_msg.edit_caption = AsyncMock()
    photo_msg.edit_text = AsyncMock()

    cb = MagicMock(spec=types.CallbackQuery)
    cb.data = "snitch:pardon:99903:b:505"
    cb.from_user = User(id=777001, is_bot=False, first_name="Admin", username="root_mod")
    cb.message = photo_msg
    cb.bot = polled_main_bot
    cb.answer = AsyncMock()

    with patch("bot_helpers.is_admin", return_value=True), \
         patch("admin_manager.safe_callback_answer", new_callable=AsyncMock) as mock_ans:
        await admin_manager.handle_snitch_callback(cb)

    photo_msg.edit_text.assert_not_called()
    photo_msg.edit_caption.assert_awaited_once()
    cap_arg = photo_msg.edit_caption.call_args.kwargs.get("caption", "")
    assert "Решение принято:</b> Оправдал и размутил" in cap_arg
    assert photo_msg.edit_caption.call_args.kwargs.get("reply_markup") is None
    mock_ans.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_report_context_recovers_from_dm_after_cache_clear(isolated_test_db):
    """
    Verify _resolve_report_context recovers author_id, board_id, and post_num from the
    admin DM text even if _REPORT_CONTEXT_CACHE was cleared after a restart.
    """
    import main

    main._REPORT_CONTEXT_CACHE.clear()
    msg = MagicMock(spec=types.Message)
    msg.text = (
        "🚨 РЕПОРТ В /po/\n\n"
        "👤 На кого: 44556677 (Аноним)\n"
        "📩 Пост: #612345\n"
    )
    msg.caption = None

    ctx = await main._resolve_report_context("0_-100123_999", board_id="b", message=msg)
    assert ctx is not None
    assert ctx["author_id"] == 44556677
    assert ctx["board_id"] == "po"
    assert ctx["post_num"] == 612345


def test_archive_admin_router_mounted_in_main_dp():
    """Verify archive_admin_router is mounted on main.dp so /archive & admin_archive: work."""
    import main
    assert admin_manager.archive_admin_router in main.dp.sub_routers


@pytest.mark.asyncio
async def test_archive_manager_download_media_bytes_blocks_ssrf_and_unsafe_redirect():
    """Verify _download_media_bytes blocks private/metadata IPs and unsafe redirect targets."""
    import archive_manager

    with patch("httpx.AsyncClient") as mock_client_cls:
        data, fn = await archive_manager._download_media_bytes("http://127.0.0.1:8080/secret.png")
        assert (data, fn) == (None, "")
        data2, fn2 = await archive_manager._download_media_bytes("http://169.254.169.254/latest/meta-data/")
        assert (data2, fn2) == (None, "")
        mock_client_cls.assert_not_called()

    redirect_resp = MagicMock()
    redirect_resp.status_code = 302
    redirect_resp.headers = {"Location": "http://127.0.0.1:8080/internal"}
    redirect_resp.content = b""

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=redirect_resp)
    mock_ctx = AsyncMock()
    mock_ctx.__aenter__.return_value = mock_client
    mock_ctx.__aexit__.return_value = None

    with patch("archive_manager._is_safe_http_url", AsyncMock(side_effect=[True, False])), \
         patch("httpx.AsyncClient", return_value=mock_ctx):
        data3, fn3 = await archive_manager._download_media_bytes("https://cdn.example.com/pic.jpg")
        assert (data3, fn3) == (None, "")
        assert mock_client.get.await_count == 1


@pytest.mark.asyncio
async def test_site_posts_broadcaster_skips_shadow_posts_and_db_shadow_mutes(isolated_test_db):
    """Verify site_posts_broadcaster skips is_shadow=1 posts and DB shadow-muted authors."""
    import delivery_manager
    import shared_state

    fake_board_data = {
        "b": {
            "users": {"active": {101}, "banned": set()},
            "mutes": {},
            "shadow_mutes": {},
            "state": {"post_counter": 10},
        }
    }
    posts_batch = [
        {
            "post_num": 501,
            "thread_id": 500,
            "board_id": "b",
            "author_id": 77701,
            "content": {"text": "shadow post"},
            "is_shadow": 1,
            "timestamp": 1700000000.0,
        },
        {
            "post_num": 502,
            "thread_id": 500,
            "board_id": "b",
            "author_id": 77702,
            "content": {"text": "db shadow muted author"},
            "is_shadow": 0,
            "timestamp": 1700000001.0,
        },
    ]

    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock()
    mark_sent_mock = AsyncMock()
    db_sm_mock = AsyncMock(return_value=True)
    enqueue_mock = AsyncMock(return_value=True)

    sleep_calls = 0

    async def stop_after_one_cycle(_seconds):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError()

    with patch.dict(delivery_manager.board_data, fake_board_data, clear=True), \
         patch.dict(shared_state.GLOBAL_BOTS, {"b": mock_bot}, clear=True), \
         patch.object(delivery_manager, "messages_storage", {}), \
         patch.object(delivery_manager, "locally_created_posts", set()), \
         patch("common.database.get_and_clear_broadcast_queue", AsyncMock(return_value=posts_batch)), \
         patch("delivery_manager.mark_broadcast_posts_sent", mark_sent_mock), \
         patch("delivery_manager.enqueue_board_message", enqueue_mock), \
         patch("common.database.is_shadow_muted", db_sm_mock), \
         patch("asyncio.sleep", side_effect=stop_after_one_cycle):
        try:
            await delivery_manager.site_posts_broadcaster()
        except asyncio.CancelledError:
            pass

    mock_bot.send_message.assert_not_called()
    enqueue_mock.assert_not_awaited()
    db_sm_mock.assert_awaited_once_with(77702, "b")
    assert fake_board_data["b"]["state"]["post_counter"] == 10
    assert mark_sent_mock.await_count == 2


@pytest.mark.asyncio
async def test_periodic_publisher_prefers_b_bot_for_archive_upload_and_broadcast():
    """Verify periodic_stats_publisher uploads stats to archive via 'b' bot when both 'test' and 'b' exist."""
    import periodic_publisher

    b_bot = AsyncMock()
    test_bot = AsyncMock()
    bots = {"test": test_bot, "b": b_bot}

    upload_mock = AsyncMock(return_value=[["file_id_1"]])
    broadcast_mock = AsyncMock(return_value=(1, 0))
    sleep_calls = 0

    async def stop_after_one_cycle(_sec):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError()

    with patch.object(periodic_publisher, "_seconds_until_next_sunday_2000", return_value=(MagicMock(), 1.0)), \
         patch.object(periodic_publisher, "get_stats_media_groups", AsyncMock(return_value=[["media_grp"]])), \
         patch.object(periodic_publisher, "_upload_to_archive", upload_mock), \
         patch.object(periodic_publisher, "_broadcast_to_users", broadcast_mock), \
         patch("asyncio.sleep", side_effect=stop_after_one_cycle):
        try:
            await periodic_publisher.periodic_stats_publisher(bots, lambda: {101})
        except asyncio.CancelledError:
            pass

    upload_mock.assert_awaited_once()
    assert upload_mock.call_args.args[0] is b_bot
    broadcast_mock.assert_awaited_once()
    assert broadcast_mock.call_args.args[0] is b_bot


@pytest.mark.asyncio
async def test_thread_notifier_marks_system_alerts_as_sage():
    """Verify thread_notifier creates thread activity and bump-limit alerts with is_sage=True."""
    import delivery_manager
    import shared_state

    fake_board_data = {
        "b": {
            "user_state": {101: {"location": "main"}},
            "users": {"active": {101}, "banned": set()},
        }
    }
    fake_threads = {
        "500": {
            "title": "Test Thread",
            "stream": "ru",
            "is_archived": False,
            "bump_limit_notified": False,
            "posts": [1] * 490,
        }
    }
    fake_msgs = {
        501: {"board_id": "b", "thread_id": "500"},
        502: {"board_id": "b", "thread_id": "500"},
        503: {"board_id": "b", "thread_id": "500"},
        504: {"board_id": "b", "thread_id": "500"},
        505: {"board_id": "b", "thread_id": "500"},
    }
    created_contents = []

    async def fake_create_post(**kwargs):
        created_contents.append(dict(kwargs["content"]))
        return 600 + len(created_contents)

    sleep_calls = 0

    async def stop_after_one_tick(_sec):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            # First loop wake-up: simulate 5 new thread posts arriving while notifier slept
            shared_state.state["post_counter"] = 505
        if sleep_calls >= 3:
            raise asyncio.CancelledError()

    from types import SimpleNamespace
    fake_main_cfg = SimpleNamespace(
        THREAD_NOTIFY_THRESHOLD=5,
        MAX_POSTS_PER_THREAD=500,
        THREAD_BUMP_LIMIT_WARNING_THRESHOLD=25,
    )

    with patch.object(delivery_manager, "THREAD_BOARDS", {"b"}), \
         patch.dict(delivery_manager.board_data, fake_board_data, clear=True), \
         patch.dict(delivery_manager.messages_storage, fake_msgs, clear=True), \
         patch.dict(shared_state.state, {"post_counter": 500}, clear=False), \
         patch.object(delivery_manager, "main", fake_main_cfg), \
         patch.object(delivery_manager, "get_threads_data", return_value=fake_threads), \
         patch.object(delivery_manager, "get_stream_active_users", AsyncMock(return_value={101})), \
         patch.object(delivery_manager, "create_post", side_effect=fake_create_post), \
         patch.object(delivery_manager, "format_header", AsyncMock(return_value="header")), \
         patch.object(delivery_manager, "update_post_content", AsyncMock()), \
         patch.object(delivery_manager, "enqueue_board_message", AsyncMock()), \
         patch("asyncio.sleep", side_effect=stop_after_one_tick):
        try:
            await delivery_manager.thread_notifier()
        except asyncio.CancelledError:
            pass

    assert len(created_contents) == 2
    assert all(c.get("is_system_message") is True and c.get("is_sage") is True for c in created_contents)


@pytest.mark.asyncio
async def test_conftest_blocks_production_file_uri_and_clears_spam_shadow_state(tmp_path):
    """Verify sqlite3/aiosqlite guard blocks file: URIs pointing to production DBs in root while allowing memory/tmp."""
    import os
    import sqlite3
    import aiosqlite
    import common.spam_filter as sf

    prod_uris = [
        r"file:C:/dev/dvachbot/dvach_bot.db?mode=ro",
        r"file:///C:/dev/dvachbot/dvach_bot.db?mode=ro",
        r"file://localhost/C:/dev/dvachbot/dvach_bot.db?mode=ro",
        r"file:C:\dev\dvachbot\dvach_bot.db?mode=ro",
        "file:dvach_bot.db?mode=ro",
        "file:C%3A/dev/dvachbot/dvach%5Fbot.db?mode=ro",
        "file:tgach.db?mode=ro",
    ]
    for uri in prod_uris:
        with pytest.raises(RuntimeError, match="Production DB"):
            sqlite3.connect(uri, uri=True)
        with pytest.raises(RuntimeError, match="Production DB"):
            await aiosqlite.connect(uri, uri=True)

    # In-memory URIs and isolated tmp_path DBs (even named dvach_bot.db) remain permitted
    mem_conn = sqlite3.connect("file::memory:?cache=shared", uri=True)
    mem_conn.close()

    tmp_db = tmp_path / "dvach_bot.db"
    tmp_conn = sqlite3.connect(str(tmp_db))
    tmp_conn.execute("CREATE TABLE t (id INTEGER)")
    tmp_conn.commit()
    tmp_conn.close()

    ro_tmp_conn = sqlite3.connect(f"file:{str(tmp_db).replace(os.sep, '/')}?mode=ro", uri=True)
    ro_tmp_conn.close()

    # Spam filter import-time preload must not pollute in-memory shadow mutes in tests
    assert sf.load_active_shadow_mutes_from_db() == 0

