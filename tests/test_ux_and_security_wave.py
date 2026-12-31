# -*- coding: utf-8 -*-
"""Behavioral tests for UX and security wave fixes (items 1-10)."""

import asyncio
import sqlite3
import time
from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Chat, MessageReactionUpdated, ReactionTypeEmoji, User

import handlers.message_router as mr
import help_text
import leaderboard_card
import main
import shared_state
import stats_generator
import ttt_engine
import votemute_engine
from common.anon_identity import get_anon_id


def _make_reaction(chat_id: int, msg_id: int, user_id: int, new_emojis: list[str], old_emojis: list[str] | None = None):
    return MessageReactionUpdated(
        chat=Chat(id=chat_id, type="private"),
        message_id=msg_id,
        date=datetime.now(UTC),
        old_reaction=[ReactionTypeEmoji(type="emoji", emoji=e) for e in (old_emojis or [])],
        new_reaction=[ReactionTypeEmoji(type="emoji", emoji=e) for e in new_emojis],
        user=User(id=user_id, is_bot=False, first_name="Reactor"),
    )


def _setup_post(post_num: int, author_id: int, reactors: list[int], board_id: str = "b"):
    chat_id = 910000 + post_num
    msg_id = 5000 + (post_num % 1000)
    b_entry = shared_state.board_data.setdefault(board_id, {
        "users": {"banned": set(), "active": set()},
        "shadow_mutes": {},
        "reaction_banned_users": set(),
        "reaction_rate_tracker": {},
        "reaction_queue": {},
    })
    b_entry.setdefault("reaction_rate_tracker", {})
    b_entry.setdefault("reaction_queue", {})
    b_entry.setdefault("shadow_mutes", {})
    b_entry.setdefault("reaction_banned_users", set())
    for rid in reactors:
        b_entry["reaction_rate_tracker"][rid] = []
        b_entry["reaction_queue"][rid] = []
        shared_state.reaction_ratelimit.pop(rid, None)
    shared_state.message_to_post[(chat_id, msg_id)] = post_num
    shared_state.post_to_messages[post_num] = {author_id: msg_id + 100}
    shared_state.messages_storage[post_num] = {
        "author_id": author_id,
        "timestamp": datetime.now(UTC),
        "content": {"type": "text", "text": "test post"},
        "reactions": {"users": {}},
        "board_id": board_id,
    }
    return chat_id, msg_id


def _cleanup_post(chat_id: int, msg_id: int, post_num: int):
    shared_state.message_to_post.pop((chat_id, msg_id), None)
    shared_state.post_to_messages.pop(post_num, None)
    shared_state.messages_storage.pop(post_num, None)


# =============================================================================
# 1. Withdraw FSM (P0 Doxxing prevention + cancel + RUB -> ₪)
# =============================================================================

@pytest.mark.asyncio
async def test_withdraw_select_method_sets_entering_data_and_cancel_button():
    cb = MagicMock()
    cb.data = "wd_method_sber"
    cb.from_user = SimpleNamespace(id=701001)
    cb.answer = AsyncMock()
    cb.message = MagicMock()

    state = AsyncMock()
    rendered = {}

    async def _capture_render(callback, text, kb, category="shop"):
        rendered["text"] = text
        rendered["kb"] = kb
        rendered["category"] = category

    with patch("main._render_shop_subview", side_effect=_capture_render):
        await main.cb_select_method(cb, state)

    state.update_data.assert_awaited_once_with(wd_method="sber")
    state.set_state.assert_awaited_once_with(main.WithdrawalStates.entering_data)
    callbacks = [btn.callback_data for row in rendered["kb"].inline_keyboard for btn in row]
    assert "wd_cancel" in callbacks
    cb.answer.assert_awaited()


@pytest.mark.asyncio
async def test_withdraw_cancel_clears_fsm_state():
    cb = MagicMock()
    cb.data = "wd_cancel"
    cb.from_user = SimpleNamespace(id=701002)
    cb.answer = AsyncMock()
    state = AsyncMock()
    rendered = {}

    async def _capture_render(callback, text, kb, category="shop"):
        rendered["text"] = text
        rendered["kb"] = kb

    with patch("main._render_shop_subview", side_effect=_capture_render):
        await main.cb_withdrawal_cancel(cb, state)

    state.clear.assert_awaited_once()
    assert "отменён" in rendered["text"].lower()
    cb.answer.assert_awaited()


@pytest.mark.asyncio
async def test_withdraw_currency_uses_shekel_symbol(isolated_test_db):
    db = isolated_test_db
    uid_low = 701010
    uid_ok = 701011
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 50)", (uid_low,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 200)", (uid_ok,))
    await db.commit()

    # Low balance callback
    cb_low = MagicMock()
    cb_low.from_user = SimpleNamespace(id=uid_low)
    cb_low.answer = AsyncMock()
    state_low = AsyncMock()
    with patch("main.get_pool", AsyncMock(return_value=db)):
        await main.cb_start_withdrawal(cb_low, state_low, "b")
    alert_text = cb_low.answer.call_args.args[0]
    assert "₪" in alert_text and "RUB" not in alert_text
    state_low.set_state.assert_not_awaited()

    # Sufficient balance callback
    cb_ok = MagicMock()
    cb_ok.from_user = SimpleNamespace(id=uid_ok)
    cb_ok.answer = AsyncMock()
    state_ok = AsyncMock()
    rendered = {}

    async def _capture(_cb, text, kb, category="shop"):
        rendered["text"] = text

    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main._render_shop_subview", side_effect=_capture):
        await main.cb_start_withdrawal(cb_ok, state_ok, "b")
    assert "200 ₪" in rendered["text"] and "RUB" not in rendered["text"]
    state_ok.set_state.assert_awaited_once_with(main.WithdrawalStates.choosing_method)

    # Low balance in entering_data
    msg_low = MagicMock()
    msg_low.text = "4276 0000 0000 0000 Test User"
    msg_low.caption = None
    msg_low.from_user = SimpleNamespace(id=uid_low)
    msg_low.answer = AsyncMock()
    state_enter = AsyncMock()
    state_enter.get_data.return_value = {"wd_method": "sber"}
    with patch("main.get_pool", AsyncMock(return_value=db)):
        await main.process_withdrawal_data(msg_low, state_enter, "b")
    enter_text = msg_low.answer.call_args.args[0]
    assert "80 ₪" in enter_text and "50 ₪" in enter_text and "RUB" not in enter_text
    state_enter.clear.assert_awaited_once()


# =============================================================================
# 2. Shadowed sub-router callbacks in dp
# =============================================================================

@pytest.mark.asyncio
async def test_dp_does_not_shadow_ttt_and_votemute_callbacks():
    def _make_cb(data: str):
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=702001),
            message=None,
        )

    cas_handlers = [h for h in main.dp.callback_query.handlers if h.callback is main.cb_casino_handler]
    menu_handlers = [h for h in main.dp.callback_query.handlers if h.callback is main.handle_quick_menu_click]
    assert len(cas_handlers) == 1
    assert len(menu_handlers) == 1

    cas_h = cas_handlers[0]
    menu_h = menu_handlers[0]

    cas_ttt_ok, _ = await cas_h.check(_make_cb("cas:menu:ttt"))
    cas_hub_ok, _ = await cas_h.check(_make_cb("cas:hub"))
    assert cas_ttt_ok is False
    assert cas_hub_ok is True

    menu_vm_ok, _ = await menu_h.check(_make_cb("menu_votemute"))
    menu_main_ok, _ = await menu_h.check(_make_cb("menu_main"))
    assert menu_vm_ok is False
    assert menu_main_ok is True

    # Sub-routers own the excluded callbacks
    ttt_handlers = [h for h in ttt_engine.router.callback_query.handlers if h.callback is ttt_engine.cb_casino_ttt_menu]
    vm_handlers = [h for h in votemute_engine.votemute_router.callback_query.handlers if h.callback is votemute_engine.callback_menu_votemute]
    assert len(ttt_handlers) == 1 and (await ttt_handlers[0].check(_make_cb("cas:menu:ttt")))[0] is True
    assert len(vm_handlers) == 1 and (await vm_handlers[0].check(_make_cb("menu_votemute")))[0] is True


# =============================================================================
# 3. /fine money mint, atomic tx, receipt & 0₪ cooldown
# =============================================================================

@pytest.mark.asyncio
async def test_cmd_fine_no_money_mint_and_zero_balance_preserves_cooldown(isolated_test_db):
    db = isolated_test_db
    druzh_id = 703001
    target_poor = 703002
    target_broke = 703003
    target_rich = 703004
    now = time.time()

    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 100)", (druzh_id,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 3)", (target_poor,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 0)", (target_broke,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 50)", (target_rich,))
    await db.commit()

    def _make_msg(tid: int):
        m = MagicMock()
        m.from_user = SimpleNamespace(id=druzh_id)
        m.reply_to_message = SimpleNamespace(
            from_user=SimpleNamespace(id=tid, is_bot=False),
            message_id=9001,
        )
        m.chat = SimpleNamespace(id=-100999)
        m.bot = MagicMock()
        m.bot.send_message = AsyncMock()
        m.answer = AsyncMock()
        return m

    abu_calls = []

    async def _track_abu(_db, amount, donor_id=None, reason=""):
        abu_calls.append((amount, donor_id))

    # Case A: target balance = 3₪ -> abu_cut = 3 (NOT 5), druzh reward = 0, cooldown set
    main.USER_DRUZHINA_COOLDOWN.clear()
    msg_poor = _make_msg(target_poor)
    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.get_author_id_by_reply", AsyncMock(return_value=target_poor)), \
         patch("main._get_user_active_items", AsyncMock(side_effect=[{"badge_druzhinnik_expires": now + 3600}, {}])), \
         patch("main.is_admin", return_value=False), \
         patch("main.add_to_abu_fund", side_effect=_track_abu):
        await main.cmd_fine(msg_poor, "b")

    assert abu_calls == [(3.0, target_poor)]
    assert druzh_id in main.USER_DRUZHINA_COOLDOWN
    poor_text = msg_poor.bot.send_message.call_args_list[0].kwargs["text"]
    assert "-3 ₪" in poor_text
    assert "+0 ₪" in poor_text
    assert "(3 ₪ ушло в Фонд Абу)" in poor_text
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (target_poor,)) as c:
        assert (await c.fetchone())[0] == 0.0
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (druzh_id,)) as c:
        assert (await c.fetchone())[0] == 100.0

    # Case B: target balance = 0₪ -> NO cooldown, NO abu credit, NO target DM
    main.USER_DRUZHINA_COOLDOWN.clear()
    abu_calls.clear()
    msg_broke = _make_msg(target_broke)
    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.get_author_id_by_reply", AsyncMock(return_value=target_broke)), \
         patch("main._get_user_active_items", AsyncMock(side_effect=[{"badge_druzhinnik_expires": now + 3600}, {}])), \
         patch("main.is_admin", return_value=False), \
         patch("main.add_to_abu_fund", side_effect=_track_abu):
        await main.cmd_fine(msg_broke, "b")

    assert abu_calls == []
    assert druzh_id not in main.USER_DRUZHINA_COOLDOWN
    assert msg_broke.bot.send_message.call_count == 1  # only public reply, no DM to target
    broke_text = msg_broke.bot.send_message.call_args_list[0].kwargs["text"]
    assert "(0 ₪ ушло в Фонд Абу)" in broke_text
    assert "суточный лимит сохранён" in broke_text

    # Case C: deduct returns False -> NO abu credit, NO reward, NO cooldown
    main.USER_DRUZHINA_COOLDOWN.clear()
    abu_calls.clear()
    msg_rich = _make_msg(target_rich)
    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.get_author_id_by_reply", AsyncMock(return_value=target_rich)), \
         patch("main._get_user_active_items", AsyncMock(side_effect=[{"badge_druzhinnik_expires": now + 3600}, {}])), \
         patch("main.is_admin", return_value=False), \
         patch("main.deduct_user_global_balance", AsyncMock(return_value=(False, 50.0))), \
         patch("main.add_to_abu_fund", side_effect=_track_abu):
        await main.cmd_fine(msg_rich, "b")

    assert abu_calls == []
    assert druzh_id not in main.USER_DRUZHINA_COOLDOWN

    # Case D: normal target balance = 50₪ -> deducts 15, abu 5, druzh +10
    main.USER_DRUZHINA_COOLDOWN.clear()
    abu_calls.clear()
    msg_ok = _make_msg(target_rich)
    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.get_author_id_by_reply", AsyncMock(return_value=target_rich)), \
         patch("main._get_user_active_items", AsyncMock(side_effect=[{"badge_druzhinnik_expires": now + 3600}, {}])), \
         patch("main.is_admin", return_value=False), \
         patch("main.add_to_abu_fund", side_effect=_track_abu):
        await main.cmd_fine(msg_ok, "b")

    assert abu_calls == [(5.0, target_rich)]
    assert druzh_id in main.USER_DRUZHINA_COOLDOWN
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (target_rich,)) as c:
        assert (await c.fetchone())[0] == 35.0
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (druzh_id,)) as c:
        assert (await c.fetchone())[0] == 110.0


# =============================================================================
# 4. Silent post drop reply outside shadow mute
# =============================================================================

@pytest.mark.asyncio
async def test_handle_message_replies_on_process_new_post_none(isolated_test_db):
    uid = 704001
    board_id = "b"
    shared_state.board_data[board_id] = {
        "shadow_mutes": {},
        "mutes": {},
        "users": {"active": {uid}, "banned": set()},
        "user_settings": {uid: {}},
    }

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=uid, is_bot=False)
    msg.chat = SimpleNamespace(id=uid, type="private")
    msg.bot = MagicMock(id=777)
    msg.content_type = "text"
    msg.text = "Привет борда, тестовый пост"
    msg.caption = None
    msg.html_text = "Привет борда, тестовый пост"
    msg.entities = None
    msg.caption_entities = None
    msg.reply_to_message = None
    msg.forward_date = None
    msg.forward_from = None
    msg.forward_from_chat = None
    msg.forward_origin = None
    msg.media_group_id = None
    msg.delete = AsyncMock()
    msg.reply = AsyncMock()

    with patch("handlers.message_router.is_admin", return_value=False), \
         patch("handlers.message_router.check_spam", AsyncMock(return_value=(False, None))), \
         patch("handlers.message_router.process_new_post", AsyncMock(return_value=None)), \
         patch("handlers.message_router.process_shadow_reject", AsyncMock()) as mock_shadow:
        await mr.handle_message(msg, board_id=board_id)

    mock_shadow.assert_not_awaited()
    msg.reply.assert_awaited_once()
    assert "Не удалось опубликовать пост" in msg.reply.call_args.args[0]

    # TelegramBadRequest during reply must not propagate
    msg.reply.reset_mock()
    msg.reply.side_effect = TelegramBadRequest(method="sendMessage", message="message to be replied not found")
    with patch("handlers.message_router.is_admin", return_value=False), \
         patch("handlers.message_router.check_spam", AsyncMock(return_value=(False, None))), \
         patch("handlers.message_router.process_new_post", AsyncMock(return_value=None)):
        await mr.handle_message(msg, board_id=board_id)
    msg.reply.assert_awaited_once()


# =============================================================================
# 5. Reaction economy: daily pair cap & fail-closed on DB errors
# =============================================================================

@pytest.mark.asyncio
async def test_reaction_daily_pair_cap_and_other_reactor_allowed(isolated_test_db):
    db = isolated_test_db
    author_id = 705001
    reactor_1 = 705002
    reactor_2 = 705003
    posts = [820001, 820002, 820003, 820004]
    setup = [_setup_post(p, author_id, [reactor_1, reactor_2]) for p in posts]
    mr._REACTION_REWARD_BATCH_SUMS.clear()

    try:
        with patch("handlers.message_router.is_admin", return_value=False), \
             patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
             patch("handlers.message_router.update_post_content", new_callable=AsyncMock), \
             patch("handlers.message_router.get_pool", new_callable=AsyncMock, return_value=db), \
             patch("handlers.message_router.send_author_reaction_notification", new_callable=AsyncMock), \
             patch("handlers.message_router.execute_delayed_edit", new_callable=AsyncMock), \
             patch("random.random", return_value=0.10), \
             patch("random.randint", return_value=200):
            # Reactor 1 likes 4 distinct posts -> only first 3 pay
            for (cid, mid) in setup:
                shared_state.reaction_ratelimit.pop(reactor_1, None)
                await mr.handle_message_reaction(_make_reaction(cid, mid, reactor_1, ["👍"]), "b", bot=MagicMock())
            # Reactor 2 likes 4th post -> still pays!
            cid4, mid4 = setup[3]
            shared_state.reaction_ratelimit.pop(reactor_2, None)
            await mr.handle_message_reaction(_make_reaction(cid4, mid4, reactor_2, ["👍"]), "b", bot=MagicMock())

        async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (author_id,)) as cur:
            assert (await cur.fetchone())[0] == 800.0  # 3 from r1 + 1 from r2
        async with db.execute(
            "SELECT COUNT(*) FROM UserTransactions WHERE user_id = ? AND category = 'reaction_bonus'",
            (author_id,),
        ) as cur:
            assert (await cur.fetchone())[0] == 4

        # Negative penalty from reactor_1 on a 5th post is NOT suppressed by positive pair cap
        post5 = 820005
        cid5, mid5 = _setup_post(post5, author_id, [reactor_1])
        try:
            with patch("handlers.message_router.is_admin", return_value=False), \
                 patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
                 patch("handlers.message_router.update_post_content", new_callable=AsyncMock), \
                 patch("handlers.message_router.get_pool", new_callable=AsyncMock, return_value=db), \
                 patch("handlers.message_router.send_author_reaction_notification", new_callable=AsyncMock), \
                 patch("handlers.message_router.execute_delayed_edit", new_callable=AsyncMock), \
                 patch("random.random", return_value=0.10), \
                 patch("random.randint", return_value=100):
                shared_state.reaction_ratelimit.pop(reactor_1, None)
                await mr.handle_message_reaction(_make_reaction(cid5, mid5, reactor_1, ["👎"]), "b", bot=MagicMock())
        finally:
            _cleanup_post(cid5, mid5, post5)

        async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (author_id,)) as cur:
            assert (await cur.fetchone())[0] == 700.0
    finally:
        for (cid, mid), p in zip(setup, posts):
            _cleanup_post(cid, mid, p)


@pytest.mark.asyncio
async def test_reaction_dedup_and_pair_cap_fail_closed_on_db_error(isolated_test_db):
    db = isolated_test_db
    author_id = 705101
    reactor_id = 705102
    post_1 = 820101
    post_2 = 820102
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 500)", (author_id,))
    await db.commit()
    cid1, mid1 = _setup_post(post_1, author_id, [reactor_id])
    cid2, mid2 = _setup_post(post_2, author_id, [reactor_id])

    real_execute = db.execute

    class _FailingProxy:
        def __init__(self, fail_marker: str):
            self._fail_marker = fail_marker

        def execute(self, sql, params=()):
            if self._fail_marker in sql:
                raise RuntimeError("simulated db blip")
            return real_execute(sql, params)

        def __getattr__(self, name):
            return getattr(db, name)

    try:
        # 1) Fail on dedup query
        with patch("handlers.message_router.is_admin", return_value=False), \
             patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
             patch("handlers.message_router.update_post_content", new_callable=AsyncMock), \
             patch("handlers.message_router.get_pool", new_callable=AsyncMock, return_value=_FailingProxy("LIMIT 1")), \
             patch("handlers.message_router.send_author_reaction_notification", new_callable=AsyncMock), \
             patch("handlers.message_router.execute_delayed_edit", new_callable=AsyncMock), \
             patch("handlers.message_router.logger.warning") as mock_warn:
            await mr.handle_message_reaction(_make_reaction(cid1, mid1, reactor_id, ["👍"]), "b", bot=MagicMock())
            assert mock_warn.called

        # 2) Fail on pair cap COUNT(*) query
        shared_state.reaction_ratelimit.pop(reactor_id, None)
        with patch("handlers.message_router.is_admin", return_value=False), \
             patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
             patch("handlers.message_router.update_post_content", new_callable=AsyncMock), \
             patch("handlers.message_router.get_pool", new_callable=AsyncMock, return_value=_FailingProxy("COUNT(*)")), \
             patch("handlers.message_router.send_author_reaction_notification", new_callable=AsyncMock), \
             patch("handlers.message_router.execute_delayed_edit", new_callable=AsyncMock), \
             patch("handlers.message_router.logger.warning") as mock_warn2:
            await mr.handle_message_reaction(_make_reaction(cid2, mid2, reactor_id, ["👍"]), "b", bot=MagicMock())
            assert mock_warn2.called

        async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (author_id,)) as cur:
            assert (await cur.fetchone())[0] == 500.0
        async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE user_id = ?", (author_id,)) as cur:
            assert (await cur.fetchone())[0] == 0
    finally:
        _cleanup_post(cid1, mid1, post_1)
        _cleanup_post(cid2, mid2, post_2)


# =============================================================================
# 6. witching_hour.py wired into start_background_tasks without duplicate spawns
# =============================================================================

@pytest.mark.asyncio
async def test_start_background_tasks_wires_witching_hour_once():
    bot_b = MagicMock(id=706001)
    mock_pool = MagicMock()
    spawned_names = []

    def _capture_runner(factory, name):
        spawned_names.append(name)
        async def _noop():
            return None
        return _noop()

    def _capture_spawn(coro):
        coro.close()
        t = MagicMock()
        t.done.return_value = False
        return t

    main._WITCHING_HOUR_TASKS.clear()
    try:
        with patch("common.bot_pool.global_bot_pool", mock_pool), \
             patch.object(main, "start_event_loop_stall_watchdog"), \
             patch.object(main, "_run_background_task", new=_capture_runner), \
             patch.object(main, "spawn_task", side_effect=_capture_spawn):
            await main.start_background_tasks({"b": bot_b}, None)

        assert "witching_hour_scheduler" in spawned_names
        assert "witching_hour_ghost_worker" in spawned_names

        # Second call while tasks are still running must not duplicate them
        spawned_names.clear()
        with patch("common.bot_pool.global_bot_pool", mock_pool), \
             patch.object(main, "start_event_loop_stall_watchdog"), \
             patch.object(main, "_run_background_task", new=_capture_runner), \
             patch.object(main, "spawn_task", side_effect=_capture_spawn):
            await main.start_background_tasks({"b": bot_b}, None)

        assert "witching_hour_scheduler" not in spawned_names
        assert "witching_hour_ghost_worker" not in spawned_names
    finally:
        main._WITCHING_HOUR_TASKS.clear()


# =============================================================================
# 7 & 8. RUB -> ₪, /rates, /help, /pay shorthand & min amount text
# =============================================================================

def test_rates_help_leaderboard_and_stats_card_copy():
    rates_text, _ = main._get_tgach_rates_content()
    assert "100–2,000 ₪" in rates_text
    assert "x2 в НГ-ивент" in rates_text
    assert "+150..850 ₪" in rates_text
    assert "-75..-320 ₪" in rates_text
    assert "1 Шекель (₪) = 1 RUB" not in rates_text

    # help_text RU / EN / JP sync
    assert "3–6" in help_text.HELP_HUB_PAGES_RU["actions"]
    assert "/ny_gift" in help_text.HELP_HUB_PAGES_RU["economy"]
    assert "/chad_hit" in help_text.HELP_HUB_PAGES_RU["actions"]
    assert "/ny_gift" in help_text.HELP_HUB_PAGES_RU["all"]
    assert "/chad_hit" in help_text.HELP_HUB_PAGES_RU["all"]

    assert "3–6" in help_text.HELP_HUB_PAGES_EN["actions"]
    assert "(self or reply)" not in help_text.HELP_HUB_PAGES_EN["actions"]
    assert "(reply)" in help_text.HELP_HUB_PAGES_EN["actions"]
    assert "/ny_gift" in help_text.HELP_HUB_PAGES_EN["economy"]
    assert "/chad_hit" in help_text.HELP_HUB_PAGES_EN["actions"]

    assert "3〜6" in help_text.HELP_HUB_PAGES_JP["actions"]
    assert "自分または相手" not in help_text.HELP_HUB_PAGES_JP["actions"]
    assert "自分不可" in help_text.HELP_HUB_PAGES_JP["actions"]
    assert "/ny_gift" in help_text.HELP_HUB_PAGES_JP["economy"]
    assert "/chad_hit" in help_text.HELP_HUB_PAGES_JP["actions"]

    # leaderboard_card uses ₪
    mem_conn = sqlite3.connect(":memory:")
    mem_conn.execute("CREATE TABLE Users (user_id INTEGER, board_id TEXT, balance REAL, is_isolated INTEGER DEFAULT 0)")
    mem_conn.execute("INSERT INTO Users VALUES (1, 'b', 5000, 0)")
    with patch("leaderboard_card.connect_stats_db", return_value=mem_conn):
        lb = leaderboard_card.fetch_leaderboard_data("b", mode="balance")
    assert lb.unit == "₪"

    # stats_generator draw_user_stats_card succeeds with ₪
    buf = stats_generator.draw_user_stats_card({"user_id": 123, "balance": 15000})
    assert buf.getvalue()[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.asyncio
async def test_pay_shorthand_half_variants_and_min_text():
    for text, expected in [
        ("/payhalf", "/pay half"),
        ("/payпол", "/pay пол"),
        ("/payполовина", "/pay половина"),
        ("/pay50%", "/pay 50%"),
        ("/pay50% [Локада6]", "/pay 50% [Локада6]"),
    ]:
        msg = MagicMock()
        msg.text = text
        with patch("main.cmd_pay", AsyncMock()) as mock_pay:
            await main.cmd_pay_shorthand(msg, board_id="b", stream="ru")
            mock_pay.assert_awaited_once()
            assert mock_pay.call_args.kwargs["raw_command_text"] == expected

    # Fractional < 1 shows 10 ₪ min aligned with amount < 10 check
    msg_frac = MagicMock()
    msg_frac.text = "/pay 0.5"
    msg_frac.caption = None
    msg_frac.from_user = SimpleNamespace(id=708001)
    msg_frac.reply_to_message = SimpleNamespace(from_user=SimpleNamespace(id=708002, is_bot=False))
    msg_frac.bot = SimpleNamespace(id=999)
    msg_frac.reply = AsyncMock()
    mock_db = MagicMock()
    with patch("main.get_pool", AsyncMock(return_value=mock_db)), \
         patch("main._is_user_isolated_any", AsyncMock(return_value=False)), \
         patch("main.get_user_global_balance", AsyncMock(return_value=1000.0)), \
         patch("main.get_author_id_by_reply", AsyncMock(return_value=708002)), \
         patch.object(mock_db, "execute") as m_exec:
        cur = MagicMock()
        cur.fetchone = AsyncMock(return_value=None)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=cur)
        cm.__aexit__ = AsyncMock(return_value=False)
        m_exec.return_value = cm
        await main.cmd_pay(msg_frac, board_id="b")
    assert "10 ₪" in msg_frac.reply.call_args.args[0]


# =============================================================================
# 9. /drop suffix parsing and invalid-arg usage hint
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize("cmd_text,expected_amount", [
    ("/drop 5k", 5000),
    ("/drop 2к", 2000),
    ("/drop 500₪", 500),
])
async def test_cmd_drop_parses_suffixes(cmd_text, expected_amount):
    msg = MagicMock()
    msg.text = cmd_text
    msg.caption = None
    msg.from_user = SimpleNamespace(id=709001)
    msg.chat = SimpleNamespace(id=709001)
    msg.bot = MagicMock()
    msg.reply = AsyncMock()

    fake_drop = SimpleNamespace(drop_id="drop_test_1")
    with patch("main.get_pool", AsyncMock(return_value=MagicMock())), \
         patch("main.get_user_global_balance", AsyncMock(return_value=10000.0)), \
         patch("drop_engine.create_money_drop", AsyncMock(return_value=(True, "ok", fake_drop))) as mock_create, \
         patch("drop_engine.record_drop_message_db", AsyncMock()), \
         patch("banner_manager.send_banner_message", AsyncMock(return_value=None)), \
         patch("main.spawn_task", side_effect=lambda c: c.close()):
        await main.cmd_drop(msg, "b")

    mock_create.assert_awaited_once()
    assert mock_create.call_args.kwargs["amount"] == expected_amount


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_text", ["/drop -50", "/drop abc"])
async def test_cmd_drop_invalid_args_show_usage_hint(bad_text):
    msg = MagicMock()
    msg.text = bad_text
    msg.caption = None
    msg.from_user = SimpleNamespace(id=709002)
    msg.reply = AsyncMock()

    with patch("main.get_pool", AsyncMock(return_value=MagicMock())), \
         patch("main.get_user_global_balance", AsyncMock(return_value=5000.0)), \
         patch("drop_engine.get_drop_creator_keyboard") as mock_picker:
        await main.cmd_drop(msg, "b")

    mock_picker.assert_not_called()
    msg.reply.assert_awaited_once()
    assert "Укажи корректную сумму дропа" in msg.reply.call_args.args[0]


# =============================================================================
# 10. /dopros atomic bribe, TTL pruning & clear inline buttons on other copy
# =============================================================================

@pytest.mark.asyncio
async def test_dopros_ttl_pruning_and_atomic_bribe_and_clear_buttons(isolated_test_db):
    db = isolated_test_db
    init_id = 710001
    target_id = 710002
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 80)", (target_id,))
    await db.commit()

    main.USER_DOPROS_COOLDOWN.clear()
    main.ACTIVE_DOPROS.clear()

    # Seed stale entry (> 30 min)
    stale_id = "stale123"
    main.ACTIVE_DOPROS[stale_id] = {
        "target_id": target_id,
        "initiator_id": init_id,
        "board_id": "b",
        "created_at": time.time() - (main.DOPROS_TTL_SEC + 120),
        "messages": [],
    }

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=init_id)
    msg.reply_to_message = SimpleNamespace(from_user=SimpleNamespace(id=target_id, is_bot=False), message_id=3001)
    msg.chat = SimpleNamespace(id=-100777)
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock(side_effect=[
        SimpleNamespace(chat=SimpleNamespace(id=-100777), message_id=4001),
        SimpleNamespace(chat=SimpleNamespace(id=target_id), message_id=4002),
    ])
    msg.answer = AsyncMock()

    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.get_author_id_by_reply", AsyncMock(return_value=target_id)), \
         patch("main.is_admin", return_value=False):
        await main.cmd_dopros(msg, "b")

    assert stale_id not in main.ACTIVE_DOPROS
    assert len(main.ACTIVE_DOPROS) == 1
    dopros_id = next(iter(main.ACTIVE_DOPROS.keys()))
    assert main.ACTIVE_DOPROS[dopros_id]["messages"] == [(-100777, 4001), (target_id, 4002)]

    # Successful bribe from DM copy clears buttons on group copy (-100777, 4001)
    cb = MagicMock()
    cb.data = f"dopros_bribe:{dopros_id}"
    cb.from_user = SimpleNamespace(id=target_id)
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.edit_message_reply_markup = AsyncMock(
        side_effect=TelegramBadRequest(method="editMessageReplyMarkup", message="message is not modified")
    )
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=target_id)
    cb.message.message_id = 4002
    cb.message.edit_text = AsyncMock()

    abu_calls = []

    async def _track_abu(_db, amount, donor_id=None, reason=""):
        abu_calls.append((amount, donor_id))

    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.add_to_abu_fund", side_effect=_track_abu):
        await main.cb_dopros_action(cb, "b")

    assert abu_calls == [(50.0, target_id)]
    assert "ДЕЛО ЗАКРЫТО!" in cb.message.edit_text.call_args.args[0]
    cb.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=-100777,
        message_id=4001,
        reply_markup=None,
    )
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (target_id,)) as cur:
        assert (await cur.fetchone())[0] == 30.0

    # When deduct_user_global_balance returns (False, _), Abu fund is NOT credited and suspect gets muted
    fail_id = "fail456"
    main.ACTIVE_DOPROS[fail_id] = {
        "target_id": target_id,
        "initiator_id": init_id,
        "board_id": "b",
        "created_at": time.time(),
        "messages": [(-100777, 5001), (target_id, 5002)],
    }
    cb_fail = MagicMock()
    cb_fail.data = f"dopros_bribe:{fail_id}"
    cb_fail.from_user = SimpleNamespace(id=target_id)
    cb_fail.answer = AsyncMock()
    cb_fail.bot = MagicMock()
    cb_fail.bot.edit_message_reply_markup = AsyncMock()
    cb_fail.message = MagicMock()
    cb_fail.message.chat = SimpleNamespace(id=target_id)
    cb_fail.message.message_id = 5002
    cb_fail.message.edit_text = AsyncMock()
    abu_calls.clear()

    with patch("main.get_pool", AsyncMock(return_value=db)), \
         patch("main.deduct_user_global_balance", AsyncMock(return_value=(False, 30.0))), \
         patch("main.add_to_abu_fund", side_effect=_track_abu), \
         patch("main.update_shadow_mute", AsyncMock()) as mock_smute:
        await main.cb_dopros_action(cb_fail, "b")

    assert abu_calls == []
    mock_smute.assert_awaited_once()
    assert "ВЗЯТКА НЕ ПРОШЛА!" in cb_fail.message.edit_text.call_args.args[0]
    cb_fail.bot.edit_message_reply_markup.assert_awaited_once_with(
        chat_id=-100777,
        message_id=5001,
        reply_markup=None,
    )

    # Stale entry rejected by cb_dopros_action directly
    old_id = "old789"
    main.ACTIVE_DOPROS[old_id] = {
        "target_id": target_id,
        "initiator_id": init_id,
        "board_id": "b",
        "created_at": time.time() - (main.DOPROS_TTL_SEC + 60),
        "messages": [],
    }
    cb_old = MagicMock()
    cb_old.data = f"dopros_bribe:{old_id}"
    cb_old.from_user = SimpleNamespace(id=target_id)
    cb_old.answer = AsyncMock()
    await main.cb_dopros_action(cb_old, "b")
    assert old_id not in main.ACTIVE_DOPROS
    assert "архив" in cb_old.answer.call_args.args[0]


# =============================================================================
# 11. apply_mimicry_reaction_to_post allowlist & 1-emoji cap
# =============================================================================

@pytest.mark.asyncio
async def test_apply_mimicry_reaction_filters_allowlist_and_caps_at_one():
    from reaction_mimicry_engine import ALLOWED_MIMICRY_EMOJIS

    post_num = 829991
    virtual_uid = 770100005
    shared_state.messages_storage[post_num] = {
        "author_id": 711001,
        "timestamp": datetime.now(UTC),
        "content": {"type": "text", "text": "hello mimic"},
        "reactions": {"users": {}},
        "board_id": "b",
    }
    try:
        allowed_list = list(ALLOWED_MIMICRY_EMOJIS)
        assert len(allowed_list) >= 2
        e1, e2 = allowed_list[0], allowed_list[1]

        with patch("handlers.message_router.update_post_content", AsyncMock()) as mock_upd, \
             patch("handlers.message_router.execute_delayed_edit", AsyncMock()):
            ok_bad = await mr.apply_mimic_reaction_to_post(
                post_num, virtual_uid, ["INVALID_EMOJI", "not-allowed"], bot_instance=MagicMock(), board_id="b"
            )
            assert ok_bad is False
            mock_upd.assert_not_awaited()
            assert virtual_uid not in shared_state.messages_storage[post_num]["reactions"]["users"]

            ok_cap = await mr.apply_mimic_reaction_to_post(
                post_num, virtual_uid, ["INVALID", e1, e2], bot_instance=MagicMock(), board_id="b"
            )
            assert ok_cap is True
            mock_upd.assert_awaited_once()
            saved = shared_state.messages_storage[post_num]["reactions"]["users"][virtual_uid]
            assert len(saved) == 1
            assert saved[0] in ALLOWED_MIMICRY_EMOJIS
    finally:
        shared_state.messages_storage.pop(post_num, None)

