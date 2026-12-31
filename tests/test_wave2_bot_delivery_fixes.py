# -*- coding: utf-8 -*-
"""
tests/test_wave2_bot_delivery_fixes.py — Behavioral tests for Wave 2 bot & delivery fixes.

Covers:
1. TrustEnvAiohttpSession.create_session (with/without proxy, pool limits, smart_timeout, no leaked TCPConnector).
2. Soft deactivation (deactivate_users_from_board_batch) instead of DELETE on Forbidden/dead/whisper block.
3. cmd_start referral wiring to common.referral_engine.process_start_referral (regular + THREAD_BOARDS + guards).
4. GLOBAL_BOTS registration in global_bot_pool during initialize_bots & start_background_tasks.
5. /report INSERT executed inside db_transaction(db).
6. periodic_board_summary multi-board eligibility (b, sex, active boards with >=15 posts, excluding test/bunker/thread).
7. broadcaster.py ConnectionResetError/OSError retries + heavy send_timeout_sec aligned with phase budget.
8. daily_digest.py ArchiveChannels fallback + unconditional @tgach_news fallback.
"""

import asyncio
import json
import socket
import ssl
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp_socks import ProxyConnector
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import GetMe
import pytest

import broadcaster as broadcaster_mod
import daily_digest
import main
import periodic_publisher
import user_manager
from common.referral_engine import (
    REFERRAL_REWARD_REFEREE,
    REFERRAL_REWARD_REFERRER,
    get_or_create_referral_code,
)
from shared_state import BroadcastConfig


# =============================================================================
# 1. TrustEnvAiohttpSession
# =============================================================================


@pytest.mark.asyncio
async def test_trust_env_session_no_proxy_applies_limits_and_smart_timeout():
    ssl_ctx = ssl.create_default_context()
    smart_timeout = aiohttp.ClientTimeout(total=45, connect=20, sock_connect=20, sock_read=30)
    session_obj = main.TrustEnvAiohttpSession(
        proxy=None,
        timeout=45,
        smart_timeout=smart_timeout,
        connector_kwargs={
            "limit": 300,
            "limit_per_host": 100,
            "ttl_dns_cache": 300,
            "enable_cleanup_closed": True,
            "force_close": False,
            "family": socket.AF_INET,
            "ssl": ssl_ctx,
        },
    )
    assert not hasattr(session_obj, "_create_session")
    assert session_obj.closed is True

    try:
        client_session = await session_obj.create_session()
        assert isinstance(client_session, aiohttp.ClientSession)
        assert client_session.trust_env is True
        assert client_session.timeout == smart_timeout
        conn = client_session.connector
        assert isinstance(conn, aiohttp.TCPConnector)
        assert not isinstance(conn, ProxyConnector)
        assert conn.limit == 300
        assert conn.limit_per_host == 100
        assert session_obj.closed is False

        # Reuse open session
        assert await session_obj.create_session() is client_session

        # Verify make_request forwards smart_timeout when timeout is None
        with patch.object(
            main.AiohttpSession,
            "make_request",
            new=AsyncMock(return_value={"ok": True}),
        ) as mock_super:
            await session_obj.make_request(MagicMock(), GetMe())
            assert mock_super.call_args.kwargs["timeout"] is smart_timeout

        # Close and recreate cleanly
        await session_obj.close()
        assert session_obj.closed is True
        recreated = await session_obj.create_session()
        assert recreated is not client_session
        assert not recreated.closed
    finally:
        await session_obj.close()


@pytest.mark.asyncio
async def test_trust_env_session_with_proxy_uses_proxy_connector_with_limits():
    ssl_ctx = ssl.create_default_context()
    smart_timeout = aiohttp.ClientTimeout(total=45, connect=20, sock_connect=20, sock_read=30)
    session_obj = main.TrustEnvAiohttpSession(
        proxy="socks5://127.0.0.1:1080",
        timeout=45,
        smart_timeout=smart_timeout,
        connector_kwargs={
            "limit": 300,
            "limit_per_host": 100,
            "ttl_dns_cache": 300,
            "enable_cleanup_closed": True,
            "force_close": False,
            "family": socket.AF_INET,
            "ssl": ssl_ctx,
        },
    )
    try:
        client_session = await session_obj.create_session()
        assert client_session.trust_env is False
        assert client_session.timeout == smart_timeout
        conn = client_session.connector
        assert isinstance(conn, ProxyConnector)
        assert conn.limit == 300
        assert conn.limit_per_host == 100
    finally:
        await session_obj.close()


@pytest.mark.asyncio
async def test_initialize_bots_does_not_leak_tcp_connector_and_registers_pool():
    fake_bot = MagicMock()
    fake_bot.id = 77712345
    fake_bot.get_me = AsyncMock(return_value=SimpleNamespace(username="test_b_bot"))
    mock_pool = MagicMock()
    mock_pool.register_external_bot = MagicMock(return_value=77712345)

    with patch.dict(main.BOARD_CONFIG, {"b": {"token": "77712345:FAKE_TOKEN_FOR_TEST"}}, clear=True), \
         patch.object(main, "Bot", return_value=fake_bot), \
         patch("aiohttp.TCPConnector") as mock_tcp, \
         patch("common.bot_pool.global_bot_pool", mock_pool):
        active_bots, sess = await main.initialize_bots()
        try:
            assert "b" in active_bots
            mock_tcp.assert_not_called()
            mock_pool.register_external_bot.assert_called_once_with(fake_bot)
            assert isinstance(sess, main.TrustEnvAiohttpSession)
            assert sess._extra_connector_kwargs["limit"] == 300
            assert sess._extra_connector_kwargs["limit_per_host"] == 100
            assert sess._extra_connector_kwargs["ttl_dns_cache"] == 300
        finally:
            await sess.close()


# =============================================================================
# 2. Soft deactivation instead of hard DELETE (no orphan BankDeposits)
# =============================================================================


@pytest.mark.asyncio
async def test_forbidden_and_dead_user_handlers_soft_deactivate(isolated_test_db):
    db = isolated_test_db
    uid = 505001
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, status) VALUES (?, 'b', 1234.0, 'active')",
        (uid,),
    )
    await db.execute(
        "INSERT INTO BankDeposits (user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, status) "
        "VALUES (?, 'b', 'basic', 500.0, 0.05, ?, ?, ?, 'active')",
        (uid, time.time(), time.time() + 86400, time.time()),
    )

    test_board_data = {"b": {"users": {"active": {uid}, "banned": set()}, "user_settings": {}}}

    # A. main._handle_telegram_forbidden_error
    fake_msg = SimpleNamespace(from_user=SimpleNamespace(id=uid))
    fake_update = SimpleNamespace(message=fake_msg, callback_query=None)
    with patch.object(main, "board_data", test_board_data), \
         patch.object(main, "get_board_id", return_value="b"), \
         patch.object(main, "purge_users_from_board_ram", new=AsyncMock()):
        await main._handle_telegram_forbidden_error(fake_update)

    async with db.execute("SELECT status, balance FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] == "blocked" and row[1] == 1234.0
    async with db.execute("SELECT COUNT(*) FROM BankDeposits WHERE user_id = ?", (uid,)) as cur:
        assert (await cur.fetchone())[0] == 1

    # Re-activate and test B. periodic_publisher._purge_dead_user
    await db.execute("UPDATE Users SET status = 'active' WHERE user_id = ? AND board_id = 'b'", (uid,))
    with patch("shared_state.board_data", {"b": {"users": {"active": {uid}, "banned": set()}}}):
        await periodic_publisher._purge_dead_user(uid, "b")

    async with db.execute("SELECT status, balance FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] == "blocked" and row[1] == 1234.0

    # Re-activate and test C. user_manager.cmd_whisper on TelegramForbiddenError
    await db.execute("UPDATE Users SET status = 'active' WHERE user_id = ? AND board_id = 'b'", (uid,))
    whisper_msg = MagicMock()
    whisper_msg.from_user = SimpleNamespace(id=909001)
    whisper_msg.reply_to_message = SimpleNamespace(message_id=42)
    whisper_msg.text = "/whisper secret hello"
    whisper_msg.caption = None
    whisper_msg.delete = AsyncMock()
    whisper_msg.answer = AsyncMock()
    whisper_msg.bot = MagicMock()
    whisper_msg.bot.send_message = AsyncMock(
        side_effect=TelegramForbiddenError(method=MagicMock(), message="Forbidden: bot was blocked")
    )

    with patch.object(user_manager, "get_author_id_by_reply", new=AsyncMock(return_value=uid)), \
         patch.object(user_manager, "board_data", {"b": {"users": {"active": {uid}, "banned": set()}}}):
        await user_manager.cmd_whisper(whisper_msg, board_id="b", stream="ru")

    async with db.execute("SELECT status, balance FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] == "blocked" and row[1] == 1234.0


# =============================================================================
# 3. cmd_start referral wiring to common.referral_engine.process_start_referral
# =============================================================================


@pytest.mark.asyncio
async def test_cmd_start_wires_process_start_referral_and_guards(isolated_test_db):
    db = isolated_test_db
    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('thread', '/thread/', 'Threads')"
    )
    referrer_id = 310000001
    referee_id = 320000002
    ref_code = await get_or_create_referral_code(db, referrer_id)

    def _make_msg(uid: int, text: str):
        m = MagicMock()
        m.from_user = SimpleNamespace(id=uid, username="anon")
        m.chat = SimpleNamespace(id=uid, type="private")
        m.text = text
        m.caption = None
        m.bot = MagicMock()
        m.bot.send_message = AsyncMock()
        m.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="test_tgach_bot"))
        m.answer = AsyncMock(return_value=AsyncMock())
        m.delete = AsyncMock()
        return m

    test_board_data = {
        "b": {"users": {"active": set(), "banned": set()}, "user_settings": {}},
        "thread": {"users": {"active": set(), "banned": set()}, "user_settings": {}},
    }

    with patch.object(main, "board_data", test_board_data), \
         patch.object(main, "get_pool", new=AsyncMock(return_value=db)), \
         patch.object(main, "add_or_activate_user", new=AsyncMock()), \
         patch.object(main, "send_welcome_sequence", new=AsyncMock(return_value=True)), \
         patch.object(main, "send_active_pin_to_new_user", new=AsyncMock()), \
         patch.object(main, "spawn_task", side_effect=lambda coro: coro.close()):
        # 1. Valid referral on regular board
        await main.cmd_start(_make_msg(referee_id, f"/start ref_{ref_code}"), state=AsyncMock(), board_id="b", stream="ru")

        async with db.execute("SELECT referrer_id, referred_id, reward_amount FROM Referrals WHERE referred_id = ?", (referee_id,)) as cur:
            ref_row = await cur.fetchone()
        assert ref_row is not None
        assert ref_row[0] == referrer_id
        assert ref_row[2] == REFERRAL_REWARD_REFERRER

        async with db.execute("SELECT balance, referrals_count FROM Users WHERE user_id = ? AND board_id = 'b'", (referrer_id,)) as cur:
            r_row = await cur.fetchone()
        assert r_row[0] == REFERRAL_REWARD_REFERRER
        assert r_row[1] == 1

        async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (referee_id,)) as cur:
            e_row = await cur.fetchone()
        assert e_row[0] == REFERRAL_REWARD_REFEREE

        async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE category IN ('referral', 'referral_welcome')") as cur:
            assert (await cur.fetchone())[0] == 2

        # 2. Unknown referral code ref_foo -> no crash, no phantom rows
        await main.cmd_start(_make_msg(330000003, "/start ref_foo"), state=AsyncMock(), board_id="b", stream="ru")
        async with db.execute("SELECT COUNT(*) FROM Referrals") as cur:
            assert (await cur.fetchone())[0] == 1

        # 3. Telegram service bot ID rejected
        await main.cmd_start(_make_msg(777000, f"/start ref_{ref_code}"), state=AsyncMock(), board_id="b", stream="ru")
        async with db.execute("SELECT COUNT(*) FROM Referrals") as cur:
            assert (await cur.fetchone())[0] == 1

        # 4. Referral on THREAD_BOARDS still executes before early return
        referee_thread = 340000004
        with patch.object(main, "THREAD_BOARDS", {"thread"}), \
             patch.object(main, "generate_threads_page", new=AsyncMock(return_value=("threads", None))):
            await main.cmd_start(
                _make_msg(referee_thread, f"/start ref_{ref_code}"),
                state=AsyncMock(),
                board_id="thread",
                stream="ru",
            )
        async with db.execute("SELECT referrer_id, board_id FROM Referrals WHERE referred_id = ?", (referee_thread,)) as cur:
            tr_row = await cur.fetchone()
        assert tr_row is not None and tr_row[0] == referrer_id and tr_row[1] == "thread"


@pytest.mark.asyncio
async def test_cmd_start_thread_payload_does_not_hit_db_pool():
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=404040)
    msg.chat = SimpleNamespace(id=404040, type="private")
    msg.text = "/start thread_99999"
    msg.caption = None
    msg.bot = MagicMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    with patch.object(main, "THREAD_BOARDS", {"b"}), \
         patch.object(main, "get_threads_data", return_value={}), \
         patch.object(main, "get_pool", new=AsyncMock()) as mock_get_pool, \
         patch.object(main, "generate_threads_page", new=AsyncMock(return_value=("catalog", None))):
        await main.cmd_start(msg, state=AsyncMock(), board_id="b", stream="ru")
        mock_get_pool.assert_not_awaited()


# =============================================================================
# 4. start_background_tasks registers bots and keeps tagging_worker
# =============================================================================


@pytest.mark.asyncio
async def test_start_background_tasks_registers_global_bots_and_keeps_tagging():
    bot_b = MagicMock(id=111001)
    bot_sex = MagicMock(id=222002)
    mock_pool = MagicMock()
    mock_pool.register_external_bot = MagicMock()
    spawned_coros = []

    def _capture_spawn(coro):
        spawned_coros.append(coro)
        coro.close()
        return MagicMock()

    with patch("common.bot_pool.global_bot_pool", mock_pool), \
         patch.object(main, "start_event_loop_stall_watchdog"), \
         patch.object(main, "spawn_task", side_effect=_capture_spawn):
        tasks = await main.start_background_tasks({"b": bot_b, "sex": bot_sex}, None)

    registered = [c.args[0] for c in mock_pool.register_external_bot.call_args_list]
    assert bot_b in registered and bot_sex in registered
    assert len(tasks) > 0


# =============================================================================
# 5. /report INSERT uses db_transaction
# =============================================================================


@pytest.mark.asyncio
async def test_process_report_pipeline_inserts_inside_db_transaction(isolated_test_db):
    db = isolated_test_db
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
        "VALUES (12345, 'b', 555002, '{}', 'spam test', ?)",
        (time.time(),),
    )
    tx_entered = []
    real_db_tx = main.db_transaction

    class _SpyTx:
        def __init__(self, *args, **kwargs):
            self._inner = real_db_tx(*args, **kwargs)
            tx_entered.append(args[0] if args else kwargs.get("db"))

        async def __aenter__(self):
            return await self._inner.__aenter__()

        async def __aexit__(self, exc_type, exc, tb):
            return await self._inner.__aexit__(exc_type, exc, tb)

    report_msg = MagicMock()
    report_msg.chat = SimpleNamespace(id=-100111, type="supergroup")
    report_msg.from_user = SimpleNamespace(id=555001)
    report_msg.answer = AsyncMock(return_value=AsyncMock())
    report_bot = MagicMock()
    report_bot.send_message = AsyncMock()

    with patch.object(main, "get_pool", new=AsyncMock(return_value=db)), \
         patch.object(main, "db_transaction", _SpyTx), \
         patch.object(main, "fetch_user_report_dossier", new=AsyncMock(return_value=("dossier", 3, 1))), \
         patch.object(main, "analyze_report_with_ai", new=AsyncMock(return_value={"full_analysis": "Вердикт: ок"})), \
         patch.object(main, "spawn_task", side_effect=lambda coro: coro.close()), \
         patch.object(main, "ADMIN_IDS", set()):
        await main.process_report_pipeline(
            bot=report_bot,
            message=report_msg,
            reported_msg=None,
            author_id=555002,
            board_id="b",
            stream="ru",
            post_num=12345,
            reason_text="spam test",
        )

    assert tx_entered == [db]
    async with db.execute("SELECT post_num, category, reason FROM Reports WHERE post_num = 12345") as cur:
        row = await cur.fetchone()
    assert row is not None and row[1] == "user_report" and "spam test" in row[2]


# =============================================================================
# 6. periodic_board_summary multi-board eligibility
# =============================================================================


@pytest.mark.asyncio
async def test_periodic_board_summary_covers_multiple_eligible_boards(isolated_test_db):
    db = isolated_test_db
    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('x', '/x/', 'X'), ('vg', '/vg/', 'VG')"
    )
    now_ts = time.time()
    # Seed 16 posts for 'x' (eligible) and 3 posts for 'vg' (not eligible)
    for i in range(16):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
            "VALUES ('x', ?, '{}', 'post', ?)",
            (1000 + i, now_ts - 100 - i),
        )
    for i in range(3):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) "
            "VALUES ('vg', ?, '{}', 'post', ?)",
            (2000 + i, now_ts - 100 - i),
        )

    test_board_data = {
        "b": {"users": {"active": {1}, "banned": set()}},
        "sex": {"users": {"active": {2}, "banned": set()}},
        "x": {"users": {"active": {3}, "banned": set()}},
        "vg": {"users": {"active": {4}, "banned": set()}},
        "test": {"users": {"active": {5}, "banned": set()}},
        "bunker": {"users": {"active": {6}, "banned": set()}},
        "thread": {"users": {"active": {7}, "banned": set()}},
    }

    with patch.object(main, "board_data", test_board_data), \
         patch.object(main, "THREAD_BOARDS", {"thread"}):
        eligible = await main._get_eligible_auto_summary_boards()
        assert eligible == ["b", "sex", "x"]

    # Verify periodic_board_summary proceeds to 'sex' when 'b' is on cooldown
    summarized_boards = []

    async def _fake_get_prompt(bid, *args, **kwargs):
        summarized_boards.append(bid)
        return ("prompt", "info", "A" * 300, False, False)

    def _last_ts(bid: str) -> float:
        return now_ts - 100 if bid == "b" else 0.0

    with patch.object(main, "board_data", {"b": {"users": {"active": {1}, "banned": set()}}, "sex": {"users": {"active": {2}, "banned": set()}}}), \
         patch.object(main, "THREAD_BOARDS", set()), \
         patch.object(main, "_get_last_auto_summary_time", side_effect=_last_ts), \
         patch.object(main, "_set_last_auto_summary_time") as mock_set_ts, \
         patch.object(main, "_check_board_inactivity_for_auto_summary", new=AsyncMock(return_value=(True, "quiet_window_confirmed"))), \
         patch.object(main, "_get_summarize_prompt_and_chunk", side_effect=_fake_get_prompt), \
         patch.object(main, "summarize_text_with_hf", new=AsyncMock(return_value="S" * 450)), \
         patch.object(main, "create_telegraph_page_async", new=AsyncMock(return_value="https://telegra.ph/test-summary")), \
         patch.object(main, "create_post", new=AsyncMock(return_value=9991)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", new=AsyncMock()) as mock_enqueue, \
         patch("banner_manager.get_banner_delivery_payload", return_value=("", None, None)), \
         patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError]):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_board_summary()

    assert summarized_boards == ["sex"]
    assert mock_enqueue.call_args.args[0] == "sex"
    assert mock_set_ts.call_args.args[0] == "sex"


# =============================================================================
# 7. broadcaster.py ConnectionResetError/OSError retries & heavy timeout cap
# =============================================================================


@pytest.mark.asyncio
async def test_broadcaster_heavy_timeout_aligned_with_phase_budget():
    captured_timeouts = []

    async def _fake_guarded(uid, timeout_sec):
        captured_timeouts.append(timeout_sec)
        return MagicMock(message_id=101)

    cfg = BroadcastConfig(
        bot_instance=MagicMock(),
        board_id="b",
        recipients=[1],
        content={"type": "media_group", "media": [{"type": "photo", "media": b"raw"}]},
        verbose=False,
        delivery_phase="priority",
    )
    b = broadcaster_mod.MessageBroadcaster(cfg)
    with patch.object(b, "_send_one_guarded", side_effect=_fake_guarded):
        await b.broadcast()

    assert captured_timeouts
    assert captured_timeouts[0] <= 45.0
    assert captured_timeouts[0] < 120.0


@pytest.mark.asyncio
async def test_broadcaster_send_one_retries_connection_reset_and_handles_exhaustion():
    # A. Transient ConnectionResetError succeeds on retry 2
    bot_flaky = MagicMock()
    bot_flaky.send_message = AsyncMock(
        side_effect=[ConnectionResetError("TLS reset by proxy"), MagicMock(message_id=777)]
    )
    cfg = BroadcastConfig(
        bot_instance=bot_flaky,
        board_id="b",
        recipients=[111],
        content={"type": "text", "text": "hello world"},
        verbose=False,
    )
    b = broadcaster_mod.MessageBroadcaster(cfg)
    b.users_settings = {}
    b.common_formatted_body = "hello world"
    with patch("asyncio.sleep", new=AsyncMock()):
        res = await b._send_one(111, 10)
    assert res is not None
    assert bot_flaky.send_message.await_count == 2
    assert b.stats["errors"] == 0
    assert b.stats["success"] == 1

    # B. Persistent OSError increments timeouts (not errors) and logs without exc_info traceback
    bot_dead = MagicMock()
    bot_dead.send_message = AsyncMock(side_effect=OSError("persistent socket reset"))
    cfg_dead = BroadcastConfig(
        bot_instance=bot_dead,
        board_id="b",
        recipients=[222],
        content={"type": "text", "text": "hello world"},
        verbose=False,
    )
    b_dead = broadcaster_mod.MessageBroadcaster(cfg_dead)
    b_dead.users_settings = {}
    b_dead.common_formatted_body = "hello world"
    with patch("asyncio.sleep", new=AsyncMock()), \
         patch.object(broadcaster_mod.runtime_logger, "warning") as mock_warn, \
         patch.object(broadcaster_mod.runtime_logger, "error") as mock_err:
        res_dead = await b_dead._send_one(222, 10)
    assert res_dead is None
    assert b_dead.stats["timeouts"] == 1
    assert b_dead.stats["errors"] == 0
    mock_err.assert_not_called()
    assert mock_warn.called
    assert mock_warn.call_args.kwargs.get("exc_info") in (None, False)

    # C. Outer broadcast loop retries ConnectionResetError returned from _send_one_guarded
    attempts = {"n": 0}

    async def _guarded_reset(uid, timeout_sec):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return ConnectionResetError("reset")
        return MagicMock(message_id=888)

    cfg_outer = BroadcastConfig(
        bot_instance=MagicMock(),
        board_id="b",
        recipients=[333],
        content={"type": "text", "text": "outer retry"},
        verbose=False,
        delivery_phase="priority",
    )
    b_outer = broadcaster_mod.MessageBroadcaster(cfg_outer)
    with patch.object(b_outer, "_send_one_guarded", side_effect=_guarded_reset), \
         patch("asyncio.sleep", new=AsyncMock()):
        results = await b_outer.broadcast()
    assert len(results) == 1
    assert b_outer.stats["retries"] == 1
    assert b_outer.stats["errors"] == 0

    # D. asyncio.TimeoutError stays fast-fail (no internal retry sleeps)
    bot_to = MagicMock()
    bot_to.send_message = AsyncMock(side_effect=asyncio.TimeoutError())
    cfg_to = BroadcastConfig(
        bot_instance=bot_to,
        board_id="b",
        recipients=[444],
        content={"type": "text", "text": "timeout fast fail"},
        verbose=False,
    )
    b_to = broadcaster_mod.MessageBroadcaster(cfg_to)
    b_to.users_settings = {}
    b_to.common_formatted_body = "timeout fast fail"
    with patch("asyncio.sleep", new=AsyncMock()) as mock_sleep:
        res_to = await b_to._send_one(444, 10)
    assert res_to is None
    assert bot_to.send_message.await_count == 1
    mock_sleep.assert_not_awaited()
    assert b_to.stats["timeouts"] == 1


# =============================================================================
# 8. daily_digest.py ArchiveChannels fallback (no stale @tgach_news fallback)
# =============================================================================


@pytest.mark.asyncio
async def test_daily_digest_falls_back_to_archive_channels_and_tgach_news(isolated_test_db, monkeypatch):
    db = isolated_test_db
    stats = daily_digest.DailyReactionStats(
        digest_date="2026-12-20",
        start_ts=1766188800.0,
        end_ts=1766275200.0,
        total_posts=5,
        total_reactions=10,
    )

    monkeypatch.delenv("NEWS_CHANNEL", raising=False)
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())

    dead_channel = -1009990001111
    archive_channel = -1008880002222
    now_ts = time.time()
    await db.execute(
        """
        INSERT INTO ArchiveChannels (channel_id, role, status, title, priority, created_at, updated_at)
        VALUES (?, 'public_open', 'active', 'Live Archive', 1, ?, ?)
        """,
        (archive_channel, now_ts, now_ts),
    )

    # A. Static STORAGE_CHANNELS['ru'] is dead -> falls back to active ArchiveChannels DB row
    attempted = []

    async def _send_archive_ok(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        if chat_id == dead_channel:
            raise TelegramForbiddenError(method=MagicMock(), message="Forbidden: kicked")
        return MagicMock(message_id=1)

    bot_a = MagicMock()
    bot_a.send_message = AsyncMock(side_effect=_send_archive_ok)

    import shared_state
    with patch("common.config.STORAGE_CHANNELS", {"ru": dead_channel}), \
         patch.object(shared_state, "BEST_CHANNEL_ID", 0):
        ok_a = await daily_digest.publish_daily_digest(bot_a, stats, stream="ru", db=db)

    assert ok_a is True
    assert attempted == [dead_channel, archive_channel]

    # B. Both STORAGE_CHANNELS['ru'] and ArchiveChannels fail -> no stale @tgach_news fallback attempted
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    monkeypatch.delenv("NEWS_CHANNEL", raising=False)
    attempted_b = []

    async def _send_news_ok(chat_id, text, parse_mode=None):
        attempted_b.append(chat_id)
        if chat_id in (dead_channel, archive_channel):
            raise TelegramForbiddenError(method=MagicMock(), message="Forbidden: kicked")
        return MagicMock(message_id=2)

    bot_b = MagicMock()
    bot_b.send_message = AsyncMock(side_effect=_send_news_ok)

    import shared_state
    with patch("common.config.STORAGE_CHANNELS", {"ru": dead_channel}), \
         patch.object(shared_state, "NEWS_CHANNEL_ID", 0, create=True), \
         patch.object(shared_state, "BEST_CHANNEL_ID", 0):
        ok_b = await daily_digest.publish_daily_digest(bot_b, stats, stream="ru", db=db)

    assert ok_b is False
    assert "@tgach_news" not in attempted_b
    assert attempted_b == [dead_channel, archive_channel]
