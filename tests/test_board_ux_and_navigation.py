# -*- coding: utf-8 -*-
"""
tests/test_board_ux_and_navigation.py

Comprehensive test suite for Board UX, Quoting, Formatting & Navigation.
Validates:
1. >>XXXXX quote parsing: deep links, post number validation, preventing broken links on deleted/flushed posts.
2. Protection against Telegram API 'can't parse entities' errors in format_header & format_thread_post_header.
3. Inline navigation for catalog and threads: pagination, return from thread to catalog, keyboard updates.
4. Separation of PM vs Group chat behavior (thread context binding, anonymous IDs, menu ownership).
"""

import asyncio
import html
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Bot, types
from aiogram.types import Chat, InlineKeyboardMarkup, Message, User

import main
import post_helpers
from common.anon_identity import get_anon_id, generate_anon_name
from common.database import create_post, get_post_by_num, delete_post_by_num
from handlers.message_router import resolve_archive_or_inline_reply, build_quick_quote_info
from post_helpers import (
    format_header,
    format_thread_post_header,
    safe_edit_message,
    _get_author_prefix,
    _get_author_name,
)
from post_processor import NewPostProcessor, NewPostContext


# =============================================================================
# PART 1: QUOTE PARSER >>XXXXX, DEEP LINKS & BROKEN LINK PREVENTION
# =============================================================================

@pytest.mark.asyncio
async def test_resolve_archive_or_inline_reply_standard_quote(isolated_test_db):
    """Parses >>12345 and returns resolved_post_num and stripped text."""
    # Create valid post in DB
    ts = time.time()
    pnum = await create_post(
        author_id=1001,
        board_id="b",
        content={"type": "text", "text": "Hello OP"},
        timestamp=ts,
    )
    assert pnum is not None

    text_with_quote = f">>{pnum} my reply text"
    resolved_num, cleaned_text = await resolve_archive_or_inline_reply(text_with_quote)

    assert resolved_num == pnum
    assert cleaned_text == "my reply text"


@pytest.mark.asyncio
async def test_resolve_archive_or_inline_reply_invalid_numbers(isolated_test_db):
    """Rejects non-positive numbers, overflow numbers, and invalid formats."""
    # Negative number
    res, txt = await resolve_archive_or_inline_reply(">>-1 hello")
    assert res is None

    # Zero
    res, txt = await resolve_archive_or_inline_reply(">>0 hello")
    assert res is None

    # Oversized integer (> 2147483647)
    res, txt = await resolve_archive_or_inline_reply(">>9999999999999999999 hello")
    assert res is None


@pytest.mark.asyncio
async def test_resolve_archive_or_inline_reply_deleted_post_prevented(isolated_test_db):
    """
    If a post existed in PostCopies or ChannelCopies but was deleted from Posts table,
    resolve_archive_or_inline_reply MUST NOT return a broken post number.
    """
    ts = time.time()
    pnum = await create_post(
        author_id=1002,
        board_id="b",
        content={"type": "text", "text": "Post to delete"},
        timestamp=ts,
    )
    assert pnum is not None

    # Insert a stale copy manually to simulate copy leftover
    from common.db_pool import get_pool
    db = await get_pool()
    await db.execute(
        "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (?, ?, ?)",
        (pnum, 9999, 8888)
    )

    # Now delete the actual post from Posts table
    await db.execute("DELETE FROM Posts WHERE post_num = ?", (pnum,))

    # Attempting to resolve via copy message_id: should detect post is missing and return None
    res, txt = await resolve_archive_or_inline_reply(">>8888 reply")
    assert res is None


@pytest.mark.asyncio
async def test_build_quick_quote_info_deleted_post(isolated_test_db):
    """build_quick_quote_info safely returns None when target post does not exist or was deleted."""
    # Non-existent post
    quote_info = await build_quick_quote_info(9999999)
    assert quote_info is None

    # Invalid post numbers
    assert await build_quick_quote_info(0) is None
    assert await build_quick_quote_info(-50) is None
    assert await build_quick_quote_info(None) is None


@pytest.mark.asyncio
async def test_start_thread_deeplink_missing_or_deleted(isolated_test_db):
    """
    When a user arrives via /start thread_99999 and the thread was deleted,
    the bot answers with an informative notice and the catalog of active threads,
    instead of silent drop.
    """
    mock_bot = MagicMock(spec=Bot)
    mock_bot.send_message = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.text = "/start thread_99999"
    msg.caption = None
    msg.from_user = MagicMock(spec=User, id=1010, is_bot=False)
    msg.bot = mock_bot
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    state = AsyncMock()
    with patch("main.get_threads_data", return_value={}), \
         patch("main.THREAD_BOARDS", {"b"}):
        await main.cmd_start(msg, state=state, board_id="b", stream="ru")

    assert msg.answer.called
    sent_text = msg.answer.call_args[0][0]
    assert "не найден" in sent_text or "удалён" in sent_text


# =============================================================================
# PART 2: TELEGRAM API "CAN'T PARSE ENTITIES" PROTECTION
# =============================================================================

@pytest.mark.asyncio
async def test_format_header_escapes_special_characters(isolated_test_db):
    """format_header strips vanity custom_prefix (even with HTML/XSS) while keeping punitive debuffs."""
    author_id = 7771
    board_id = "b"
    evil_prefix = '<script>alert("xss")</script> & \'VIP\''

    from common.db_pool import get_pool
    db = await get_pool()
    now_ts = int(time.time())
    await db.execute(
        "INSERT INTO Users (user_id, board_id, active_items, custom_prefix, prefix_expires_at) VALUES (?, ?, ?, ?, ?)",
        (author_id, board_id, json.dumps({"shit_until": now_ts + 3600}), evil_prefix, now_ts + 3600)
    )

    hdr = await format_header(board_id=board_id, post_num=5001, author_id=author_id, stream="ru")

    assert "<script>" not in hdr
    assert "&lt;script&gt;" not in hdr
    assert "alert(" not in hdr
    assert "VIP" not in hdr
    assert "💩" in hdr
    assert "Пост №5001" in hdr


@pytest.mark.asyncio
async def test_format_thread_post_header_escapes_special_characters(isolated_test_db):
    """format_thread_post_header properly escapes local_post_num, op_marker and handles thread_info=None."""
    author_id = 7772
    board_id = "b"

    # 1. thread_info=None must not crash
    hdr_none = await format_thread_post_header(
        board_id=board_id,
        local_post_num=1,
        author_id=author_id,
        thread_info=None,
        stream="ru"
    )
    assert "1/" in hdr_none

    # 2. Special characters in local_post_num
    evil_local = "1<script>"
    hdr_evil = await format_thread_post_header(
        board_id=board_id,
        local_post_num=evil_local,  # type: ignore
        author_id=author_id,
        thread_info={"op_id": author_id},
        stream="ru"
    )
    assert "<script>" not in hdr_evil
    assert "&lt;script&gt;" in hdr_evil
    assert "(OP)" in hdr_evil


@pytest.mark.asyncio
async def test_safe_edit_message_fallback_unescapes_entities_on_parse_error():
    """
    When Telegram raises 'can't parse entities', safe_edit_message falls back
    to plain text by unescaping HTML entities so the user sees clean text.
    """
    mock_bot = MagicMock(spec=Bot)
    from aiogram.exceptions import TelegramBadRequest

    # Mock edit_message_text to fail with can't parse entities on first call, succeed on second (plain text)
    parse_error = TelegramBadRequest(
        method=MagicMock(),
        message="Bad Request: can't parse entities in message text"
    )
    mock_bot.edit_message_text = AsyncMock(side_effect=[parse_error, True])

    raw_html_text = "Check out &lt;link&gt; &amp; &quot;quote&quot;"
    res = await safe_edit_message(
        target_or_bot=mock_bot,
        chat_id_or_text=12345,
        message_id_or_markup=6789,
        text=raw_html_text,
        parse_mode="HTML"
    )

    assert res is True
    assert mock_bot.edit_message_text.call_count == 2

    # Second call must be plain text with parse_mode=None and unescaped entities
    second_call = mock_bot.edit_message_text.call_args_list[1]
    fallback_text = second_call.kwargs.get("text")
    assert second_call.kwargs.get("parse_mode") is None
    assert fallback_text == 'Check out <link> & "quote"'


# =============================================================================
# PART 3: INLINE NAVIGATION OF CATALOG AND THREADS
# =============================================================================

@pytest.mark.asyncio
async def test_generate_threads_page_pagination_structure(isolated_test_db):
    """generate_threads_page correctly builds next/back pagination buttons."""
    board_id = "b"
    user_id = 9001
    ts = time.time()

    # Create 15 OP posts to test pagination (THREAD_VIEWER_PER_PAGE is 10)
    from common.database import create_thread
    for i in range(15):
        pnum = await create_post(
            author_id=user_id,
            board_id=board_id,
            content={"type": "text", "text": f"Thread #{i+1} Title"},
            timestamp=ts + i,
            post_mode="new_thread"
        )
        await create_thread(str(pnum), board_id, user_id, f"Thread #{i+1} Title", ts + i)

    # Page 0 (First page)
    text_p0, kb_p0 = await main.generate_threads_page(board_id, user_id, page=0, stream="ru")
    assert text_p0 is not None
    assert "Страница 1" in text_p0
    assert kb_p0 is not None

    last_row_p0 = kb_p0.inline_keyboard[-1]
    # Page 0 has next page, so it should have 'Вперед »' with threads_page_1
    assert any(btn.callback_data == "threads_page_1" for btn in last_row_p0)
    assert not any(btn.callback_data == "threads_page_-1" for btn in last_row_p0)

    # Page 1 (Second page)
    text_p1, kb_p1 = await main.generate_threads_page(board_id, user_id, page=1, stream="ru")
    assert text_p1 is not None
    assert "Страница 2" in text_p1
    assert kb_p1 is not None

    last_row_p1 = kb_p1.inline_keyboard[-1]
    # Page 1 has back button targeting threads_page_0
    assert any(btn.callback_data == "threads_page_0" for btn in last_row_p1)


@pytest.mark.asyncio
async def test_cq_threads_page_preserves_target_page():
    """
    Verifies cq_threads_page extracts target page number from callback.data
    and does NOT reset to hardcoded page=0.
    """
    user_id = 9002
    board_id = "b"

    cb = MagicMock(spec=types.CallbackQuery)
    cb.data = "threads_page_3"
    cb.from_user = MagicMock(spec=User, id=user_id)
    cb.answer = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.text = "📋 <b>Активные треды (Страница 1)</b>"
    msg.caption = None
    msg.edit_text = AsyncMock()
    msg.chat = MagicMock(spec=Chat, id=user_id, type="private")
    cb.message = msg
    cb.bot = MagicMock(spec=Bot)

    with patch("main.generate_threads_page", new_callable=AsyncMock) as mock_gen, \
         patch("main.THREAD_BOARDS", {"b"}), \
         patch.dict("main.user_last_thread_action", {}, clear=True):
        mock_gen.return_value = ("Catalog Page 3", InlineKeyboardMarkup(inline_keyboard=[]))
        await main.cq_threads_page(cb, board_id=board_id, stream="ru")

        # Must be called with page=3, NOT page=0!
        assert mock_gen.called
        assert mock_gen.call_args.kwargs.get("page") == 3 or mock_gen.call_args[0][2] == 3


@pytest.mark.asyncio
async def test_cq_threads_page_handles_photo_banner_without_delete():
    """
    When threads catalog was sent with a photo banner (message.caption instead of message.text),
    cq_threads_page safely updates the caption rather than crashing or deleting and recreating.
    """
    user_id = 9003
    board_id = "b"

    cb = MagicMock(spec=types.CallbackQuery)
    cb.data = "threads_page_1"
    cb.from_user = MagicMock(spec=User, id=user_id)
    cb.answer = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.text = None
    msg.caption = "📋 <b>Активные треды</b>"
    msg.photo = [MagicMock()]
    msg.chat = MagicMock(spec=Chat, id=user_id, type="private")
    cb.message = msg
    cb.bot = MagicMock(spec=Bot)

    with patch("main.generate_threads_page", new_callable=AsyncMock) as mock_gen, \
         patch("post_helpers.safe_edit_message", new_callable=AsyncMock) as mock_edit, \
         patch("main.THREAD_BOARDS", {"b"}), \
         patch.dict("main.user_last_thread_action", {}, clear=True):
        mock_gen.return_value = ("Catalog Page 2", InlineKeyboardMarkup(inline_keyboard=[]))
        await main.cq_threads_page(cb, board_id=board_id, stream="ru")

        assert mock_edit.called
        assert mock_edit.call_args[0][1] == "Catalog Page 2"


@pytest.mark.asyncio
async def test_cq_threads_page_blocks_foreign_user_in_group():
    """
    In public groups, foreign users clicking pagination buttons on another user's catalog
    are blocked by check_menu_owner and shown an alert.
    """
    chat_id = -100555999
    owner_id = 9004
    stranger_id = 9005

    from common.bot_helpers import record_menu_owner
    record_menu_owner(chat_id, 1234, owner_id)

    cb = MagicMock(spec=types.CallbackQuery)
    cb.data = "threads_page_1"
    cb.from_user = MagicMock(spec=User, id=stranger_id)
    cb.answer = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.message_id = 1234
    msg.text = "📋 <b>Активные треды</b>"
    msg.caption = None
    msg.chat = MagicMock(spec=Chat, id=chat_id, type="supergroup")
    cb.message = msg

    with patch("main.THREAD_BOARDS", {"b"}), \
         patch.dict("main.user_last_thread_action", {}, clear=True):
        await main.cq_threads_page(cb, board_id="b", stream="ru")

    assert cb.answer.called
    assert any("чужое меню" in str(c) for c in cb.answer.call_args_list)
    assert any(c.kwargs.get("show_alert") is True or (len(c.args) > 1 and c.args[1] is True) for c in cb.answer.call_args_list)


# =============================================================================
# PART 4: SEPARATION OF PM VS GROUP BEHAVIOR & ANONYMITY
# =============================================================================

@pytest.mark.asyncio
async def test_post_processor_pm_vs_group_thread_context():
    """
    In private messages (chat_type='private'), user's saved location in user_state
    binds their post to that thread.
    In group chats (chat_type='supergroup'), user's PM location must NOT hijack
    group messages into that thread!
    """
    board_id = "b"
    user_id = 9101

    mock_bot = MagicMock(spec=Bot)
    mock_bot.id = 123456

    b_data = {
        'users': {'active': {user_id}, 'banned': set()},
        'user_state': {user_id: {'location': '555'}},
        'threads_data': {'555': {'title': 'Thread 555', 'posts': [555], 'subscribers': {user_id}}}
    }

    # 1. Private chat: thread_id must be bound to '555'
    ctx_pm = NewPostContext(
        bot_instance=mock_bot,
        board_id=board_id,
        user_id=user_id,
        content={"type": "text", "text": "Hello PM"},
        reply_to_post=None,
        is_shadow_muted=False,
        chat_type="private"
    )
    proc_pm = NewPostProcessor(ctx_pm)
    proc_pm.b_data = b_data
    with patch("post_processor.THREAD_BOARDS", {board_id}), \
         patch("shared_state.THREAD_BOARDS", {board_id}):
        await proc_pm._determine_recipients_and_thread()

    assert proc_pm.thread_id == "555"

    # 2. Group chat: thread_id must NOT be hijacked by user_state location; stays None (board post)
    ctx_group = NewPostContext(
        bot_instance=mock_bot,
        board_id=board_id,
        user_id=user_id,
        content={"type": "text", "text": "Hello Group"},
        reply_to_post=None,
        is_shadow_muted=False,
        chat_type="supergroup"
    )
    proc_group = NewPostProcessor(ctx_group)
    proc_group.b_data = b_data
    with patch("post_processor.THREAD_BOARDS", {board_id}), \
         patch("shared_state.THREAD_BOARDS", {board_id}):
        await proc_group._determine_recipients_and_thread()

    assert proc_group.thread_id is None


@pytest.mark.asyncio
async def test_anonymity_preservation_in_group_and_pm():
    """
    Ensures real Telegram username and first_name are never leaked into author name or headers.
    Authentic phonetic Anon ID is generated instead.
    """
    user_id = 9102
    post = {"author_id": user_id}
    # Even if content has leftover name fields, _get_author_name handles it safely
    content_clean = {}

    author_name = _get_author_name(post, content_clean, board_id="b", lang="ru")
    assert "Анон [" in author_name
    anon_id = get_anon_id(user_id, stream="ru")
    assert anon_id in author_name

    # Check isolation mode
    b_data = {
        'user_settings': {user_id: {'is_isolated': True}}
    }
    with patch("shared_state.board_data", {"b": b_data}):
        isolated_name = _get_author_name(post, content_clean, board_id="b", lang="ru")
        assert isolated_name == "Анон"
        assert "[" not in isolated_name
