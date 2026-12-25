# -*- coding: utf-8 -*-
"""Wave 7 regression tests: routing captions, bot lookup, mimicry dedup, spam boundaries, shared_state, ProactorNoiseFilter."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError

import delivery_manager
import handlers.message_router as mr
import reaction_mimicry_worker as rmw
import shared_state
from common import spam_filter as sf
from common.anon_identity import get_anon_id
from common.task_manager import ProactorNoiseFilter


def test_caption_html_preserved_without_caption_html_text():
    """aiogram 3.x uses html_text for captions too; media without caption must not pull unrelated text."""
    media_msg = SimpleNamespace(
        content_type="photo",
        photo=[SimpleNamespace(file_id="fid_1", file_name="pic.jpg", mime_type="image/jpeg")],
        caption="spoiler bold link",
        html_text='<tg-spoiler>spoiler</tg-spoiler> <b>bold</b> <a href="https://tgach.top">link</a>',
        text=None,
    )
    assert not hasattr(media_msg, "caption_html_text")
    extracted = mr._extract_caption_html(media_msg)
    assert "<tg-spoiler>spoiler</tg-spoiler>" in extracted
    assert "<b>bold</b>" in extracted
    assert '<a href="https://tgach.top">link</a>' in extracted

    shadow_content = mr._build_shadow_echo_content(media_msg)
    assert "<tg-spoiler>spoiler</tg-spoiler>" in shadow_content["caption"]
    assert "<b>bold</b>" in shadow_content["caption"]

    # Guard: when caption is None/empty, never pull unrelated html_text
    no_cap_msg = SimpleNamespace(caption=None, html_text="<b>unrelated text</b>")
    assert mr._extract_caption_html(no_cap_msg) == ""


@pytest.mark.asyncio
async def test_album_complete_preserves_html_text_caption():
    """delivery_manager.complete_media_group_after_delay reads html_text (not non-existent caption_html_text)."""
    mg_key = "chat_w7:mg_html"
    shared_state.current_media_groups[mg_key] = {
        "status": "collecting",
        "raw_messages": [],
        "board_id": "b",
        "author_id": 111,
    }
    photo = SimpleNamespace(file_id="fid_album", file_unique_id="uid_album", file_name=None, mime_type=None)
    msg = SimpleNamespace(
        message_id=10,
        content_type="photo",
        caption="hello world",
        html_text="<i>hello</i> <tg-spoiler>world</tg-spoiler>",
        photo=[photo],
        video=None,
        document=None,
        audio=None,
        forward_origin=None,
        forward_from=None,
        forward_from_chat=None,
    )
    assert not hasattr(msg, "caption_html_text")
    shared_state.current_media_groups[mg_key]["raw_messages"] = [msg]

    captured = {}

    async def fake_process(key, group, bot):
        captured["caption"] = group.get("caption", "")

    fake_main = SimpleNamespace(sanitize_html=lambda s: s, sent_media_groups=None)
    try:
        with patch("delivery_manager.main", fake_main), \
             patch("delivery_manager.process_complete_media_group", side_effect=fake_process):
            await delivery_manager.complete_media_group_after_delay(mg_key, MagicMock(), delay=0.0)
        assert "<i>hello</i>" in captured["caption"]
        assert "<tg-spoiler>world</tg-spoiler>" in captured["caption"]
    finally:
        shared_state.current_media_groups.pop(mg_key, None)


@pytest.mark.asyncio
async def test_late_media_group_item_during_processing_routes_to_overflow():
    """A late album message arriving while status=='processing' is routed to ':late:1' instead of lost."""
    base_key = "777001:mg_late"
    sentinel_msg = MagicMock()
    sentinel_msg.message_id = 1

    shared_state.current_media_groups[base_key] = {
        "status": "processing",
        "raw_messages": [sentinel_msg],
        "processed_messages": {1},
        "source_message_ids": {1},
        "reply_to_post": 4242,
        "reply_to_message_id": 99,
        "board_id": "b",
        "author_id": 777001,
    }

    late_msg = MagicMock()
    late_msg.media_group_id = "mg_late"
    late_msg.message_id = 2
    late_msg.chat.id = 777001
    late_msg.from_user.id = 777001
    late_msg.bot = AsyncMock()
    late_msg.caption = "late photo caption"
    late_msg.html_text = "<b>late photo caption</b>"
    del late_msg.caption_html_text
    late_msg.reply_to_message = None
    late_msg.delete = AsyncMock()
    late_msg.date = datetime.now(UTC)

    shared_state.board_data["b"]["users"]["active"].add(777001)
    spawned = []

    def fake_spawn(coro, name=None):
        spawned.append(coro)
        coro.close()
        return MagicMock()

    try:
        with patch("handlers.message_router.is_admin", return_value=False), \
             patch("handlers.message_router.is_user_in_memory_shadow_muted", return_value=False), \
             patch("common.database.get_shadow_mute_info", new_callable=AsyncMock, return_value={"is_muted": False}), \
             patch("common.spam_filter.is_repost_from_public", return_value=False), \
             patch("common.spam_filter.get_user_total_posts", new_callable=AsyncMock, return_value=100), \
             patch("common.spam_filter.check_flood", return_value=(False, "")), \
             patch("handlers.message_router.spawn_task", side_effect=fake_spawn), \
             patch("handlers.message_router.resolve_archive_or_inline_reply", new_callable=AsyncMock, return_value=(None, "")):
            await mr.handle_media_group_init(late_msg, board_id="b", stream="ru")

        # Original processing group must remain untouched
        assert shared_state.current_media_groups[base_key]["raw_messages"] == [sentinel_msg]
        # Late arrival must live in overflow key with preserved caption & inherited reply
        overflow_key = f"{base_key}:late:1"
        assert overflow_key in shared_state.current_media_groups
        ov = shared_state.current_media_groups[overflow_key]
        assert ov["raw_messages"] == [late_msg]
        assert "<b>late photo caption</b>" in ov["caption"]
        assert ov["reply_to_post"] == 4242
        assert ov["reply_to_message_id"] == 99
        assert overflow_key in shared_state.media_group_timers
    finally:
        shared_state.current_media_groups.pop(base_key, None)
        shared_state.current_media_groups.pop(f"{base_key}:late:1", None)
        shared_state.media_group_timers.pop(f"{base_key}:late:1", None)
        shared_state.board_data["b"]["users"]["active"].discard(777001)


def test_mimic_bot_lookup_uses_real_pool_methods():
    """Neither message_router nor reaction_mimicry_worker relies on non-existent global_bot_pool.get_bot()."""
    main_bot = MagicMock(name="main_bot")
    board_bot = MagicMock(name="board_bot")
    fake_pool = SimpleNamespace(get_main_bot=lambda: main_bot)
    assert not hasattr(fake_pool, "get_bot")

    with patch("shared_state.GLOBAL_BOTS", {"po": board_bot}), \
         patch("common.bot_pool.global_bot_pool", fake_pool):
        assert mr._resolve_interactive_bot("po") is board_bot
        assert mr._resolve_interactive_bot("b") is main_bot
        assert rmw._resolve_mimic_bot("po") is board_bot
        assert rmw._resolve_mimic_bot("b") is main_bot


@pytest.mark.asyncio
async def test_send_author_reaction_notification_skips_upload_only_bots():
    """After TelegramForbiddenError on primary bot, fallback skips upload-only pool workers."""
    primary_bot = AsyncMock()
    primary_bot.send_message = AsyncMock(side_effect=TelegramForbiddenError(method=MagicMock(), message="blocked"))

    upload_bot = AsyncMock()
    upload_bot.send_message = AsyncMock()

    main_bot = AsyncMock()
    main_bot.send_message = AsyncMock()

    fake_pool = SimpleNamespace(
        get_main_bot=lambda: main_bot,
        all_bots=[upload_bot, main_bot],
        is_upload_only_bot=lambda b: b is upload_bot,
    )

    with patch("common.bot_pool.global_bot_pool", fake_pool):
        ok = await mr.send_author_reaction_notification(
            author_id=424242,
            notify_text="liked",
            bot_instance=primary_bot,
        )

    assert ok is True
    upload_bot.send_message.assert_not_awaited()
    main_bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_message_reaction_dedups_mimicry_categories(isolated_test_db):
    """DB dedup query in handle_message_reaction includes reaction_mimicry_bonus and reaction_mimicry_penalty."""
    db = isolated_test_db
    author_id = 991001
    reactor_id = 770100007
    post_num = 5501
    board_id = "b"
    reactor_tag = get_anon_id(reactor_id)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, "b"))
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, reaction_reward_counter) VALUES (?, ?, 1000, 1)",
        (author_id, board_id),
    )
    await db.execute(
        """
        INSERT INTO UserTransactions (user_id, amount, category, description, timestamp)
        VALUES (?, 200, 'reaction_mimicry_bonus', ?, ?)
        """,
        (author_id, f"Реакция на пост #{post_num} [{reactor_tag}]", time.time()),
    )
    await db.commit()

    shared_state.messages_storage[post_num] = {
        "author_id": author_id,
        "board_id": board_id,
        "timestamp": time.time() - 60,
        "content": {"type": "text", "text": "post"},
        "reactions": {"users": {}},
    }
    shared_state.message_to_post[(reactor_id, 1234)] = post_num
    shared_state.board_data[board_id]["users"]["active"].add(reactor_id)

    fake_reaction = SimpleNamespace(
        user=SimpleNamespace(id=reactor_id),
        chat=SimpleNamespace(id=reactor_id),
        message_id=1234,
        old_reaction=[],
        new_reaction=[SimpleNamespace(emoji="👍")],
        bot=AsyncMock(),
    )

    try:
        with patch("handlers.message_router.get_pool", new_callable=AsyncMock, return_value=db), \
             patch("handlers.message_router.is_admin", return_value=False), \
             patch("handlers.message_router.update_post_content", new_callable=AsyncMock), \
             patch("handlers.message_router.spawn_task", side_effect=lambda c: c.close() or MagicMock()):
            await mr.handle_message_reaction(fake_reaction, board_id=board_id)

        async with db.execute(
            "SELECT balance FROM Users WHERE user_id = ? AND board_id = ?", (author_id, board_id)
        ) as cur:
            row = await cur.fetchone()
        assert row is not None and row[0] == 1000
    finally:
        shared_state.messages_storage.pop(post_num, None)
        shared_state.message_to_post.pop((reactor_id, 1234), None)
        shared_state.board_data[board_id]["users"]["active"].discard(reactor_id)
        mr._daily_mimic_author_rewards.pop(author_id, None)


def test_spam_filter_word_boundary_and_stop_words_no_link_mixing():
    """Word entries use boundaries (no veteran substring false positives); link hits never count toward STOP_WORDS_FLOOD."""
    sf.set_spam_filter_words("b", {"кал", "бот", "t.me/badspam"})
    sf.reset_stop_words_tracker()
    try:
        # Substrings inside normal Russian words must NOT match
        assert sf.is_spam_filtered("локальный робот на работе работает, калории в норме", "b", user_id=3000) is False
        # Standalone banned word MUST match
        assert sf.is_spam_filtered("это полный кал!", "b", user_id=3000) is True
        # URL entry keeps substring matching
        assert sf.is_spam_filtered("заходите на t.me/badspam прямо сейчас", "b", user_id=3000) is True

        # check_stop_words_violation must NOT count check_link_or_ad_spam hits toward STOP_WORDS_FLOOD
        with patch("common.spam_filter.check_link_or_ad_spam", return_value=(True, "promo")) as mock_link:
            for i in range(4):
                triggered, _, dur = sf.check_stop_words_violation(
                    user_id=987654,
                    board_id="b",
                    text="обычное ветеранское сообщение со ссылкой https://example.com",
                    now_ts=1000.0 + i,
                )
                assert triggered is False
                assert dur == 0
            mock_link.assert_not_called()
    finally:
        sf.set_spam_filter_words("b", set())
        sf.reset_stop_words_tracker()


@pytest.mark.asyncio
async def test_spam_filter_eviction_and_no_inline_alter_table():
    """Eviction drops oldest entries instead of arbitrary first 1000 keys; multi-board mute never runs ALTER TABLE."""
    sf._bayan_tracker.clear()
    try:
        now = 10000.0
        for uid in range(5002):
            ts = now - 10.0 if uid == 5000 else now - (6000.0 - uid)
            if uid == 0:
                ts = now - 5.0  # inserted first, MUST survive eviction because it is fresh!
            sf._bayan_tracker[uid].append((ts, f"fp:{uid}", None, None))
        sf.check_bayan(user_id=99999, content="x" * 120, msg_type="text", board_id="b", now_ts=now)
        assert 0 in sf._bayan_tracker
        assert 1 not in sf._bayan_tracker
    finally:
        sf._bayan_tracker.clear()

    # No inline ALTER TABLE inside apply_shadow_mute_multi_boards
    executed_sqls = []

    class FakeDb:
        in_transaction = False

        async def execute(self, sql, params=None):
            executed_sqls.append(sql)

        async def executemany(self, sql, seq):
            executed_sqls.append(sql)
            if "reason" in sql:
                raise Exception("no column named reason")

    sf.clear_in_memory_shadow_mutes(717171)
    try:
        with patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=FakeDb()):
            await sf.apply_shadow_mute_multi_boards(717171, ["b", "po"], duration_seconds=60.0, reason="test")
        assert not any("ALTER TABLE" in s.upper() for s in executed_sqls)
        assert any("INSERT OR REPLACE INTO Mutes (user_id, board_id, mute_type, expires_at, thread_id)" in s for s in executed_sqls)
    finally:
        sf.clear_in_memory_shadow_mutes(717171)


@pytest.mark.asyncio
async def test_shared_state_db_transaction_and_bounded_structures():
    """remove_blocked_user_copies uses db_transaction; LazyStorageLock is loop-aware; thread_locks keeps locked locks."""
    uid = 445566
    shared_state.post_to_messages[8801] = {uid: 77}
    shared_state.message_to_post[(uid, 77)] = 8801

    tx_entered = False
    tx_exited = False
    executed_sqls = []

    class FakeTx:
        def __init__(self, db):
            self.db = db

        async def __aenter__(self):
            nonlocal tx_entered
            tx_entered = True
            return self

        async def __aexit__(self, exc_type, exc, tb):
            nonlocal tx_exited
            tx_exited = True

    class FakeDb:
        async def execute(self, sql, params=None):
            executed_sqls.append(sql)

        async def commit(self):
            raise AssertionError("remove_blocked_user_copies must use db_transaction, not raw db.commit()")

    with patch("common.db_pool.get_pool", new_callable=AsyncMock, return_value=FakeDb()), \
         patch("common.db_pool.db_transaction", FakeTx):
        await shared_state.remove_blocked_user_copies(uid)

    assert tx_entered and tx_exited
    assert any("DELETE FROM PostCopies WHERE recipient_id IN" in s for s in executed_sqls)

    # Loop-aware LazyStorageLock
    lazy = shared_state.LazyStorageLock()
    lock_loop1 = lazy.lock
    other_loop_lock = []

    def run_in_new_loop():
        loop2 = asyncio.new_event_loop()
        try:
            async def grab():
                async with lazy:
                    other_loop_lock.append(lazy.lock)
            loop2.run_until_complete(grab())
        finally:
            loop2.close()

    await asyncio.to_thread(run_in_new_loop)
    assert len(other_loop_lock) == 1
    assert other_loop_lock[0] is not lock_loop1

    # _SafeLockBoundedDict never evicts locked asyncio.Lock
    sdict = shared_state._SafeLockBoundedDict(asyncio.Lock, max_size=2)
    locked_lock = sdict["t_locked"]
    await locked_lock.acquire()
    try:
        _ = sdict["t_2"]
        _ = sdict["t_3"]
        assert "t_locked" in sdict
        assert sdict["t_locked"] is locked_lock
        assert "t_2" not in sdict
    finally:
        locked_lock.release()

    # _persona_processed_posts auto-bounds
    shared_state._persona_processed_posts.clear()
    try:
        shared_state._persona_processed_posts.update(range(1, 3201))
        assert len(shared_state._persona_processed_posts) <= 3000
    finally:
        shared_state._persona_processed_posts.clear()


@pytest.mark.asyncio
async def test_reaction_mimicry_worker_spawn_task_to_thread_and_reward_prune():
    """MimicryJitterQueue uses spawn_task and asyncio.to_thread; daily reward cache prunes stale entries."""
    queue = rmw.MimicryJitterQueue()
    to_thread_funcs = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(fn, *args, **kwargs):
        to_thread_funcs.append(fn)
        return await real_to_thread(fn, *args, **kwargs)

    spawned_names = []

    def fake_spawn(coro, name=None):
        spawned_names.append(name)
        coro.close()
        task = MagicMock()
        task.done.return_value = True
        return task

    with patch("reaction_mimicry_worker.load_mimicry_state", return_value={"pending_jitter_tasks": []}) as mock_load, \
         patch("reaction_mimicry_worker.save_mimicry_state"), \
         patch("reaction_mimicry_worker.spawn_task", side_effect=fake_spawn), \
         patch("reaction_mimicry_worker.asyncio.to_thread", side_effect=spy_to_thread):
        queue.start()
        assert "mimicry_jitter_load_state" in spawned_names
        assert "mimicry_jitter_consumer" in spawned_names
        await queue.load_state()
        await queue.save_state()
        assert mock_load in to_thread_funcs
        assert any(getattr(fn, "__name__", "") == "_persist" for fn in to_thread_funcs)

    now = time.time()
    rmw._daily_mimic_author_rewards.clear()
    rmw._daily_mimic_author_rewards[1] = [now - 90000.0]
    rmw._daily_mimic_author_rewards[2] = [now - 10.0]
    rmw._prune_daily_mimic_author_rewards(now, max_entries=10)
    assert 1 not in rmw._daily_mimic_author_rewards
    assert 2 in rmw._daily_mimic_author_rewards
    rmw._daily_mimic_author_rewards.clear()


def test_proactor_noise_filter_allows_unrelated_transport_errors():
    """ProactorNoiseFilter suppresses socket-reset/closed-pipe noise but keeps unrelated errors."""
    nf = ProactorNoiseFilter()

    # Suppressed noise
    assert nf.filter(logging.LogRecord("asyncio", logging.ERROR, "", 0, "ConnectionResetError: [WinError 10054] reset", (), None)) is False
    assert nf.filter(logging.LogRecord("asyncio", logging.ERROR, "", 0, "ValueError: I/O operation on closed pipe", (), None)) is False
    assert nf.filter(logging.LogRecord("asyncio", logging.ERROR, "", 0, "Exception in callback _ProactorBasePipeTransport._call_connection_lost()", (), None)) is False

    # Allowed real errors mentioning _ProactorBasePipeTransport / _call_connection_lost
    rec_with_exc = logging.LogRecord(
        "asyncio",
        logging.ERROR,
        "",
        0,
        "Exception in callback _ProactorBasePipeTransport._call_connection_lost()",
        (),
        (RuntimeError, RuntimeError("unexpected bug"), None),
    )
    assert nf.filter(rec_with_exc) is True
    assert nf.filter(logging.LogRecord("asyncio", logging.ERROR, "", 0, "Error inside _ProactorBasePipeTransport: TypeError", (), None)) is True
    assert nf.filter(logging.LogRecord("asyncio", logging.ERROR, "", 0, "Bug in _call_connection_lost: KeyError('x')", (), None)) is True
