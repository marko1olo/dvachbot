# -*- coding: utf-8 -*-
"""
tests/test_reaction_and_casino_fixes.py
Verifies:
1. Reaction notification delivery:
   - Immediate dispatch helper send_author_reaction_notification.
   - Fallback when reply_to_message_id fails with TelegramBadRequest.
   - Fallback to other bots in global_bot_pool when primary bot is blocked or chat not found.
2. execute_delayed_edit notification fallback resilience.
3. Casino cooldown UX:
   - When callback query trips cooldown, answers callback with alert and never destroys game UI.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter


@pytest.mark.asyncio
async def test_send_author_reaction_notification_success():
    from handlers.message_router import send_author_reaction_notification

    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock())

    ok = await send_author_reaction_notification(
        author_id=12345,
        notify_text="🔥 Анон двачует пост #100",
        reply_to_message_id=999,
        bot_instance=bot
    )

    assert ok is True
    bot.send_message.assert_called_once_with(
        12345,
        "🔥 Анон двачует пост #100",
        reply_to_message_id=999,
        parse_mode="HTML",
        disable_notification=True,
    )


@pytest.mark.asyncio
async def test_send_author_reaction_notification_reply_fallback():
    from handlers.message_router import send_author_reaction_notification

    bot = MagicMock()
    # First call with reply_to fails with TelegramBadRequest; second call without reply_to succeeds
    bot.send_message = AsyncMock(side_effect=[
        TelegramBadRequest(method="send_message", message="Bad Request: reply message not found"),
        MagicMock()
    ])

    ok = await send_author_reaction_notification(
        author_id=12345,
        notify_text="🔥 Анон двачует пост #100",
        reply_to_message_id=999,
        bot_instance=bot
    )

    assert ok is True
    assert bot.send_message.call_count == 2
    # Verify second call was without reply_to_message_id
    bot.send_message.assert_called_with(
        12345,
        "🔥 Анон двачует пост #100",
        parse_mode="HTML",
        disable_notification=True,
    )


@pytest.mark.asyncio
async def test_send_author_reaction_notification_bot_pool_fallback():
    from handlers.message_router import send_author_reaction_notification

    bot1 = MagicMock()
    # bot1 is blocked or has no chat
    bot1.send_message = AsyncMock(side_effect=TelegramForbiddenError(method="send_message", message="Forbidden: bot was blocked by the user"))

    bot2 = MagicMock()
    bot2.send_message = AsyncMock(return_value=MagicMock())

    mock_pool = MagicMock()
    mock_pool.get_main_bot.return_value = bot2
    mock_pool.all_bots = [bot1, bot2]

    with patch("common.bot_pool.global_bot_pool", mock_pool):
        ok = await send_author_reaction_notification(
            author_id=12345,
            notify_text="🔥 Анон двачует пост #100",
            reply_to_message_id=None,
            bot_instance=bot1
        )

        assert ok is True
        bot2.send_message.assert_called_once_with(
            12345,
            "🔥 Анон двачует пост #100",
            parse_mode="HTML",
            disable_notification=True,
        )


@pytest.mark.asyncio
async def test_execute_delayed_edit_fallback_without_reply():
    from delivery_manager import execute_delayed_edit

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=[
        TelegramBadRequest(method="send_message", message="Bad Request: message to be replied not found"),
        MagicMock()
    ])

    with patch("delivery_manager.edit_post_for_all_recipients", new_callable=AsyncMock) as mock_edit:
        await execute_delayed_edit(
            post_num=500,
            bot_instance=bot,
            author_id=777,
            notify_text="👍 Твой пост одобрен!",
            reply_to_message_id=123,
            delay=0.01
        )

        assert bot.send_message.call_count == 2
        mock_edit.assert_called_once_with(500, bot)


@pytest.mark.asyncio
async def test_slots_spin_cooldown_toast_preserves_ui():
    import casino_engine
    import main

    callback = MagicMock()
    callback.answer = AsyncMock()
    callback.message = MagicMock()
    bot = MagicMock()

    user_id = 999999

    with patch("casino_engine.check_casino_cooldown", return_value=(False, 1.5)), \
         patch("main.safe_edit_message", new_callable=AsyncMock) as mock_edit, \
         patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:

        await main._run_slots_spin(
            bot=bot,
            chat_id=123,
            user_id=user_id,
            board_id="b",
            bet=100,
            message_to_edit=callback.message,
            callback=callback
        )

        # Must answer callback with alert toast
        callback.answer.assert_called_once()
        args, kwargs = callback.answer.call_args
        assert "Барабан еще остывает" in args[0]
        assert kwargs.get("show_alert") is True

        # Must NEVER overwrite the message or post a dead banner!
        mock_edit.assert_not_called()
        mock_banner.assert_not_called()


@pytest.mark.asyncio
async def test_send_author_reaction_notification_bad_request_continues_pool():
    from handlers.message_router import send_author_reaction_notification

    bot1 = MagicMock()
    bot1.send_message = AsyncMock(
        side_effect=TelegramBadRequest(method="send_message", message="Bad Request: PEER_ID_INVALID")
    )
    bot2 = MagicMock()
    bot2.send_message = AsyncMock(return_value=MagicMock())

    mock_pool = MagicMock()
    mock_pool.get_main_bot.return_value = bot2
    mock_pool.all_bots = [bot1, bot2]

    with patch("common.bot_pool.global_bot_pool", mock_pool):
        ok = await send_author_reaction_notification(
            author_id=12345,
            notify_text="🔥 Анон двачует пост #100",
            reply_to_message_id=None,
            bot_instance=bot1,
        )

    assert ok is True
    bot2.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_handle_message_reaction_fresh_post_and_throttled_edit():
    import time
    from datetime import datetime, UTC
    from aiogram.types import MessageReactionUpdated, Chat, User, ReactionTypeEmoji
    import shared_state
    from handlers.message_router import handle_message_reaction

    post_num = 987654
    author_id = 111222333
    reactor_id = 444555666
    board_id = "b"
    chat_id = 777888999
    msg_id = 555

    # Ensure board_data has test board
    b_entry = shared_state.board_data.setdefault(board_id, {
        "users": {"banned": set(), "active": set()},
        "shadow_mutes": {},
        "reaction_banned_users": set(),
        "reaction_rate_tracker": {},
        "reaction_queue": {},
    })
    b_entry.setdefault("reaction_rate_tracker", {})[reactor_id] = []
    b_entry.setdefault("reaction_queue", {})[reactor_id] = []
    b_entry.setdefault("shadow_mutes", {})
    b_entry.setdefault("reaction_banned_users", set())

    shared_state.reaction_ratelimit.pop(reactor_id, None)
    shared_state.author_reaction_notify_tracker.pop(author_id, None)

    async with shared_state.storage_lock:
        shared_state.message_to_post[(chat_id, msg_id)] = post_num
        shared_state.post_to_messages[post_num] = {author_id: 888}
        shared_state.messages_storage[post_num] = {
            "author_id": author_id,
            "timestamp": datetime.now(UTC),
            "content": {"type": "text", "text": "test post"},
            "reactions": {"users": {}},
            "board_id": board_id,
        }

    bot = MagicMock()
    reaction = MessageReactionUpdated(
        chat=Chat(id=chat_id, type="private"),
        message_id=msg_id,
        date=datetime.now(UTC),
        old_reaction=[],
        new_reaction=[ReactionTypeEmoji(type="emoji", emoji="🔥")],
        user=User(id=reactor_id, is_bot=False, first_name="Reactor"),
    )

    mock_db = MagicMock()
    mock_db.execute = AsyncMock()
    cursor_mock = MagicMock()
    cursor_mock.fetchone = AsyncMock(return_value=(1,))
    cm_mock = MagicMock()
    cm_mock.__aenter__ = AsyncMock(return_value=cursor_mock)
    cm_mock.__aexit__ = AsyncMock(return_value=False)
    mock_db.execute = MagicMock(return_value=cm_mock)
    # Also make await db.execute(...) work directly
    async def exec_or_cm(*args, **kwargs):
        return cursor_mock
    class HybridExecute:
        def __call__(self, *args, **kwargs):
            return self
        def __await__(self):
            async def _noop():
                return cursor_mock
            return _noop().__await__()
        async def __aenter__(self):
            return cursor_mock
        async def __aexit__(self, *args):
            return False
    mock_db.execute = HybridExecute()

    with patch("handlers.message_router.is_admin", return_value=False), \
         patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
         patch("handlers.message_router.update_post_content", new_callable=AsyncMock) as mock_upd, \
         patch("handlers.message_router.get_pool", new_callable=AsyncMock, return_value=mock_db), \
         patch("handlers.message_router.send_author_reaction_notification", new_callable=AsyncMock) as mock_notify, \
         patch("handlers.message_router.execute_delayed_edit", new_callable=AsyncMock):

        # Case 1: Fresh post with author_message_id_for_reply in post_to_messages (previously crashed with UnboundLocalError)
        await handle_message_reaction(reaction, board_id, bot=bot)
        await asyncio.sleep(0.05)

        mock_upd.assert_called_once()
        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["author_id"] == author_id
        assert mock_notify.call_args.kwargs["reply_to_message_id"] == 888
        assert mock_notify.call_args.kwargs["bot_instance"] is bot

        # Case 2: Edit throttled (>= 5 reactions in 60s), new reaction from different user still notifies author
        mock_notify.reset_mock()
        reactor_2 = 444555667
        shared_state.reaction_ratelimit.pop(reactor_2, None)
        b_entry["reaction_rate_tracker"][reactor_2] = [time.time()] * 6
        b_entry["reaction_queue"][reactor_2] = []
        reaction2 = MessageReactionUpdated(
            chat=Chat(id=chat_id, type="private"),
            message_id=msg_id,
            date=datetime.now(UTC),
            old_reaction=[],
            new_reaction=[ReactionTypeEmoji(type="emoji", emoji="👍")],
            user=User(id=reactor_2, is_bot=False, first_name="Reactor2"),
        )
        await handle_message_reaction(reaction2, board_id, bot=bot)
        await asyncio.sleep(0.05)

        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["author_id"] == author_id

    async with shared_state.storage_lock:
        shared_state.message_to_post.pop((chat_id, msg_id), None)
        shared_state.post_to_messages.pop(post_num, None)
        shared_state.messages_storage.pop(post_num, None)


@pytest.mark.asyncio
async def test_cas_slots_spin_callback_single_cooldown_check():
    """Verify clicking cas:slots:spin runs the spin once and only triggers cooldown on rapid repeat."""
    import casino_engine
    import main

    user_id = 91929394
    casino_engine.user_casino_last_action.pop(user_id, None)
    casino_engine._inflight_in_progress.pop(user_id, None)

    callback = MagicMock()
    callback.from_user = MagicMock(id=user_id)
    callback.data = "cas:slots:spin:100"
    callback.answer = AsyncMock()
    callback.bot = AsyncMock()
    callback.message = MagicMock()
    callback.message.chat = MagicMock(id=12345)
    callback.message.edit_caption = AsyncMock()

    mock_db = AsyncMock()
    try:
        with patch("main.get_pool", return_value=mock_db), \
             patch("main.get_user_global_balance", return_value=5000), \
             patch("main.deduct_user_global_balance", return_value=(True, 4900)), \
             patch("main.casino_engine.roll_slots", return_value=(["🍒", "🍒", "🍒"], 9.0, "Три Вишенки")), \
             patch("main.calculate_win_tax", return_value=(0, 900)), \
             patch("main.add_user_global_balance", return_value=5900), \
             patch("main.record_user_transaction", return_value=None), \
             patch("main.add_to_abu_fund", return_value=None), \
             patch("main.safe_edit_message", new_callable=AsyncMock, return_value=True) as mock_edit, \
             patch("asyncio.sleep", new_callable=AsyncMock):

            # 1st click after cooldown must NOT trip cooldown ("1.5с")
            await main.cb_casino_handler(callback, board_id="b")
            assert mock_edit.call_count == 2
            alert_calls = [c for c in callback.answer.call_args_list if c.kwargs.get("show_alert")]
            assert alert_calls == []

            # 2nd immediate click (< 1.5s) MUST trip cooldown alert
            callback.answer.reset_mock()
            mock_edit.reset_mock()
            await main.cb_casino_handler(callback, board_id="b")
            assert mock_edit.call_count == 0
            alert_calls = [c for c in callback.answer.call_args_list if c.kwargs.get("show_alert")]
            assert len(alert_calls) == 1
            assert "Барабан еще остывает" in alert_calls[0].args[0]
    finally:
        casino_engine.user_casino_last_action.pop(user_id, None)
        casino_engine._inflight_in_progress.pop(user_id, None)


@pytest.mark.asyncio
async def test_cas_coinflip_callback_single_cooldown_check():
    """Verify clicking cas:coin:heads flips once and only triggers cooldown on rapid repeat."""
    import casino_engine
    import main

    user_id = 91929395
    casino_engine.user_casino_last_action.pop(user_id, None)
    casino_engine._inflight_in_progress.pop(user_id, None)

    callback = MagicMock()
    callback.from_user = MagicMock(id=user_id)
    callback.data = "cas:coin:heads:100"
    callback.answer = AsyncMock()
    callback.bot = AsyncMock()
    callback.message = MagicMock()
    callback.message.chat = MagicMock(id=12345)
    callback.message.edit_caption = AsyncMock()

    mock_db = AsyncMock()
    try:
        with patch("main.get_pool", return_value=mock_db), \
             patch("main.get_user_global_balance", return_value=5000), \
             patch("main.deduct_user_global_balance", return_value=(True, 4900)), \
             patch("main.casino_engine.play_coinflip", return_value=("🦅 ОРЕЛ", True, 1.95, "Победа")), \
             patch("main.calculate_win_tax", return_value=(0, 95)), \
             patch("main.add_user_global_balance", return_value=5095), \
             patch("main.record_user_transaction", return_value=None), \
             patch("main._get_user_active_items", return_value={}), \
             patch("main.safe_edit_message", new_callable=AsyncMock, return_value=True) as mock_edit, \
             patch("asyncio.sleep", new_callable=AsyncMock):

            # 1st click must flip cleanly without tripping cooldown
            await main.cb_casino_handler(callback, board_id="b")
            assert mock_edit.call_count == 2
            alert_calls = [c for c in callback.answer.call_args_list if c.kwargs.get("show_alert")]
            assert alert_calls == []

            # 2nd immediate click (< 1.5s) MUST trip cooldown alert
            callback.answer.reset_mock()
            mock_edit.reset_mock()
            await main.cb_casino_handler(callback, board_id="b")
            assert mock_edit.call_count == 0
            alert_calls = [c for c in callback.answer.call_args_list if c.kwargs.get("show_alert")]
            assert len(alert_calls) == 1
            assert "Монетка еще не остыла" in alert_calls[0].args[0]
    finally:
        casino_engine.user_casino_last_action.pop(user_id, None)
        casino_engine._inflight_in_progress.pop(user_id, None)


