# -*- coding: utf-8 -*-
"""Wave 27 regression suite: casino, duels & PvP games cohesion, UX, privacy & resilience."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import types
from aiogram.exceptions import TelegramBadRequest

import casino_engine
import dice_duel_engine
import russian_roulette_pvp
import ttt_engine
from common.database import (
    add_user_global_balance,
    deduct_user_global_balance,
    get_user_global_balance,
)


def _all_cbs(kb):
    return [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]


def _all_texts(kb):
    return [btn.text for row in kb.inline_keyboard for btn in row]


def _get_router_cb_handler(router, func_name):
    for h in router.callback_query.handlers:
        if getattr(h.callback, "__name__", None) == func_name:
            return h.callback
    raise AssertionError(f"Callback handler {func_name} not found on router {router.name}")


def _get_router_msg_handler(router, func_name):
    for h in router.message.handlers:
        if getattr(h.callback, "__name__", None) == func_name:
            return h.callback
    raise AssertionError(f"Message handler {func_name} not found on router {router.name}")


def test_casino_hub_and_keyboards_cross_links():
    hub_kb = casino_engine.get_casino_hub_keyboard()
    hub_cbs = set(_all_cbs(hub_kb))
    assert {
        "bank_main_hub",
        "market_main_hub",
        "bet:hub",
        "battle:hub",
        "court:info",
        "shop_main_hub",
        "work_main_hub",
        "prof_wallet",
        "bonus_daily",
        "menu_main",
    } <= hub_cbs
    for row in hub_kb.inline_keyboard:
        texts = [b.text for b in row]
        assert not (any("◀️ Назад" == t for t in texts) and any("Главное меню" in t for t in texts))

    slots_1k = casino_engine.get_slots_lobby_keyboard(bet=1000, balance=10_000)
    assert any("1 000 ₪" in t for t in _all_texts(slots_1k))

    # Insufficient balance for double -> no duplicate "100 ₪" double button
    bj_tight = casino_engine.get_blackjack_replay_keyboard(bet=100, balance=150)
    assert len([c for c in _all_cbs(bj_tight) if c == "cas:bj:start:100"]) == 1
    assert not any("Удвоить" in t for t in _all_texts(bj_tight))

    # Sufficient balance for double -> shows both repeat and double
    bj_rich = casino_engine.get_blackjack_replay_keyboard(bet=100, balance=500)
    assert "cas:bj:start:100" in _all_cbs(bj_rich)
    assert "cas:bj:start:200" in _all_cbs(bj_rich)

    # Below bet (but above MIN_CASINO_BET) -> quick-exit work & daily shown on replay
    bj_low = casino_engine.get_blackjack_replay_keyboard(bet=100, balance=50)
    assert {"work_hub", "bonus_daily"} <= set(_all_cbs(bj_low))


def test_dice_lobby_and_finished_keyboards_navigation():
    lobby_low = dice_duel_engine.get_dice_lobby_keyboard(balance=10, current_bet=50)
    assert {"work_hub", "bonus_daily", "cas:menu:duel", "cas:hub", "menu_main"} <= set(_all_cbs(lobby_low))

    fin_low = dice_duel_engine.get_dice_finished_keyboard("dice_1", 100, balance=0)
    assert {
        "dice_rematch:dice_1",
        "cas:hub",
        "cas:menu:dice",
        "menu_main",
        "work_hub",
        "bonus_daily",
    } <= set(_all_cbs(fin_low))

    fin_ok = dice_duel_engine.get_dice_finished_keyboard("dice_1", 100, balance=500)
    assert {"dice_rematch:dice_1", "cas:hub", "cas:menu:dice", "menu_main"} <= set(_all_cbs(fin_ok))
    assert "work_hub" not in _all_cbs(fin_ok)


def test_rr_lobby_and_finished_keyboards_no_dead_end():
    fin_kb = russian_roulette_pvp.get_rr_game_keyboard("rr_1", is_finished=True)
    assert {"cas:menu:duel_rr", "cas:hub", "work_hub", "menu_main"} <= set(_all_cbs(fin_kb))

    lobby_low = russian_roulette_pvp.get_rr_lobby_keyboard(50, balance=0)
    assert {"work_hub", "bonus_daily", "cas:menu:dice", "cas:hub", "menu_main"} <= set(_all_cbs(lobby_low))


def test_ttt_lobby_and_finished_keyboards_and_cached_quote():
    lobby_low = ttt_engine.get_ttt_lobby_keyboard(50, balance=0)
    assert {"work_hub", "bonus_daily", "cas:menu:duel", "cas:hub", "menu_main"} <= set(_all_cbs(lobby_low))

    game = ttt_engine.TicTacToeGame(
        game_id="ttt_w27_q",
        board_id="b",
        chat_id=-1001,
        challenger_id=101,
        opponent_id=202,
        bet=100,
        status="finished",
        winner_id=101,
        finish_reason="win",
    )
    fin_kb = ttt_engine.get_ttt_game_keyboard(game)
    assert {"ttt:rematch:ttt_w27_q", "cas:menu:ttt", "cas:hub", "menu_main"} <= set(_all_cbs(fin_kb))

    t1 = ttt_engine.render_game_text(game)
    t2 = ttt_engine.render_game_text(game)
    assert game.finish_quote is not None
    assert t1 == t2


@pytest.mark.asyncio
async def test_rr_and_ttt_do_not_leak_creator_isolation(isolated_test_db):
    db = isolated_test_db
    p1, p2, p3, p4 = 87001, 87002, 87003, 87004
    for uid in (p1, p2, p3, p4):
        await add_user_global_balance(db, uid, "b", 10_000)

    # RR: opponent accept + spectator watchdog broadcast must NOT leak self-isolation
    russian_roulette_pvp.active_rr_games.clear()
    russian_roulette_pvp.user_active_rr_game.clear()
    ok_rr, _, rr_gid = await russian_roulette_pvp.create_rr_challenge("b", p1, 100)
    assert ok_rr
    russian_roulette_pvp.active_rr_games[rr_gid]["broadcast_msgs"] = [(-10099, 501)]
    await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ?", (p1,))
    await db.commit()

    ok_acc_rr, msg_acc_rr, _ = await russian_roulette_pvp.accept_rr_challenge(rr_gid, p2)
    assert ok_acc_rr is False
    assert "самоизоляц" not in msg_acc_rr.lower()

    # Re-create pending RR for watchdog broadcast test
    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (p1,))
    await db.commit()
    ok_rr2, _, rr_gid2 = await russian_roulette_pvp.create_rr_challenge("b", p1, 100)
    assert ok_rr2
    russian_roulette_pvp.active_rr_games[rr_gid2]["broadcast_msgs"] = [(-10099, 502)]
    await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ?", (p1,))
    await db.commit()

    mock_bot = AsyncMock()
    mock_bot.edit_message_text = AsyncMock()
    mock_bot.send_message = AsyncMock()
    await russian_roulette_pvp.rr_watchdog_step(bot=mock_bot)
    await asyncio.sleep(0)
    assert mock_bot.edit_message_text.await_count >= 1
    pub_rr_text = mock_bot.edit_message_text.call_args.kwargs.get("text", "")
    assert "самоизоляц" not in pub_rr_text.lower()

    # TTT: opponent accept + spectator watchdog broadcast must NOT leak self-isolation
    ttt_engine.active_ttt_games.clear()
    ttt_engine.user_active_ttt_session.clear()
    ok_t, _, t_game = await ttt_engine.create_ttt_challenge(mock_bot, -1001, "b", p3, 100)
    assert ok_t and t_game
    t_game.broadcast_msgs = [(-10088, 601)]
    await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ?", (p3,))
    await db.commit()

    ok_acc_t, msg_acc_t, _ = await ttt_engine.accept_ttt_challenge(mock_bot, t_game.game_id, p4)
    assert ok_acc_t is False
    assert "самоизоляц" not in msg_acc_t.lower()

    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (p3,))
    await db.commit()
    ok_t2, _, t_game2 = await ttt_engine.create_ttt_challenge(mock_bot, -1001, "b", p3, 100)
    assert ok_t2 and t_game2
    t_game2.broadcast_msgs = [(-10088, 602)]
    await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ?", (p3,))
    await db.commit()

    mock_bot.edit_message_text.reset_mock()
    await ttt_engine.ttt_watchdog_step(bot=mock_bot)
    await asyncio.sleep(0)
    assert mock_bot.edit_message_text.await_count >= 1
    pub_t_text = mock_bot.edit_message_text.call_args.kwargs.get("text", "")
    assert "самоизоляц" not in pub_t_text.lower()


@pytest.mark.asyncio
async def test_dice_menu_alias_caption_fallback_and_stale_cleanup(isolated_test_db):
    db = isolated_test_db
    p1, p2 = 87101, 87102
    await add_user_global_balance(db, p1, "b", 10_000)
    await add_user_global_balance(db, p2, "b", 10_000)
    dice_duel_engine.active_dice_games.clear()
    dice_duel_engine.user_active_dice_game.clear()
    dice_duel_engine.user_last_dice_created.clear()
    dice_duel_engine.pair_last_dice_duel.clear()

    # 1. cb_menu_duel_alias falls back to caption edit on photo banner
    cb_alias = MagicMock(spec=types.CallbackQuery)
    cb_alias.from_user = MagicMock(id=p1)
    cb_alias.data = "menu_duel"
    cb_alias.answer = AsyncMock()
    cb_alias.bot = AsyncMock()
    cb_alias.bot.edit_message_text = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: there is no text in the message to edit")
    )
    cb_alias.bot.edit_message_caption = AsyncMock(return_value=True)
    cb_alias.message = MagicMock(spec=types.Message)
    cb_alias.message.chat = MagicMock(id=p1)
    cb_alias.message.message_id = 777
    await dice_duel_engine.cb_menu_duel_alias(cb_alias)
    cb_alias.bot.edit_message_caption.assert_awaited_once()

    # 2. cb_dice_accept clears stale markup on expired/missing challenge
    cb_acc = _get_router_cb_handler(dice_duel_engine.router, "cb_dice_accept")
    cb_stale = MagicMock(spec=types.CallbackQuery)
    cb_stale.from_user = MagicMock(id=p2)
    cb_stale.data = "dice_accept:dice_missing_999"
    cb_stale.answer = AsyncMock()
    cb_stale.bot = AsyncMock()
    cb_stale.bot.edit_message_text = AsyncMock(return_value=True)
    cb_stale.message = MagicMock(spec=types.Message)
    cb_stale.message.chat = MagicMock(id=p2)
    cb_stale.message.message_id = 888
    await cb_acc(cb_stale)
    cb_stale.bot.edit_message_text.assert_awaited_once()
    assert cb_stale.bot.edit_message_text.call_args.kwargs.get("reply_markup") is None

    # 3. handle_dice_cancel_command clears broadcast_msgs buttons
    ok, _, gid = await dice_duel_engine.create_dice_challenge("b", p1, 200)
    assert ok
    dice_duel_engine.active_dice_games[gid]["broadcast_msgs"] = [(p2, 901)]
    msg_cancel = MagicMock(spec=types.Message)
    msg_cancel.from_user = MagicMock(id=p1)
    msg_cancel.text = "/dice cancel"
    msg_cancel.bot = AsyncMock()
    msg_cancel.bot.edit_message_text = AsyncMock(return_value=True)
    msg_cancel.answer = AsyncMock()
    cmd_entry = _get_router_msg_handler(dice_duel_engine.router, "cmd_dice_duel_entry")
    await cmd_entry(msg_cancel, board_id="b")
    msg_cancel.bot.edit_message_text.assert_awaited_once()
    assert msg_cancel.bot.edit_message_text.call_args.kwargs.get("reply_markup") is None


@pytest.mark.asyncio
async def test_dice_high_stakes_win_broadcast_and_pay_hint(isolated_test_db):
    db = isolated_test_db
    p1, p2 = 87201, 87202
    await add_user_global_balance(db, p1, "b", 500_000)
    await add_user_global_balance(db, p2, "b", 500_000)
    dice_duel_engine.active_dice_games.clear()
    dice_duel_engine.user_active_dice_game.clear()
    dice_duel_engine.user_last_dice_created.clear()
    dice_duel_engine.pair_last_dice_duel.clear()

    ok, _, gid = await dice_duel_engine.create_dice_challenge("b", p1, 60_000)
    assert ok
    ok_a, _, _ = await dice_duel_engine.accept_dice_challenge(gid, p2)
    assert ok_a

    dice_duel_engine.active_dice_games[gid]["p1_rolls"][1] = [5, 5]
    dice_duel_engine.active_dice_games[gid]["p2_rolls"][1] = [2, 3]

    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock()
    with patch("dice_duel_engine.broadcast_dice_announcement", new_callable=AsyncMock) as mock_bcast:
        ok_f, _, _ = await dice_duel_engine._finish_dice_game(gid, p1, p2, "win", mock_bot)
        assert ok_f
        await asyncio.sleep(0.05)
        mock_bcast.assert_awaited_once()

    dm_texts = [c.kwargs.get("text", "") for c in mock_bot.send_message.call_args_list]
    assert any("/pay" in t for t in dm_texts)
    assert not any(str(p1) in t or str(p2) in t for t in dm_texts)


@pytest.mark.asyncio
async def test_rr_cb_shoot_finished_preserves_card_and_cb_create_pushes(isolated_test_db):
    db = isolated_test_db
    p1, p2 = 87301, 87302
    await add_user_global_balance(db, p1, "b", 10_000)
    await add_user_global_balance(db, p2, "b", 10_000)
    russian_roulette_pvp.active_rr_games.clear()
    russian_roulette_pvp.user_active_rr_game.clear()

    # 1. cb_rr_create calls push_rr_open on open lobby creation
    cb_create = _get_router_cb_handler(russian_roulette_pvp.router, "cb_rr_create")
    cb = MagicMock(spec=types.CallbackQuery)
    cb.from_user = MagicMock(id=p1)
    cb.data = "rr:create:100:0"
    cb.answer = AsyncMock()
    cb.bot = AsyncMock()
    cb.message = MagicMock(spec=types.Message)
    cb.message.chat = MagicMock(id=p1, type="private")
    cb.message.message_id = 1001
    cb.message.edit_caption = AsyncMock(return_value=cb.message)
    with patch("event_push_engine.push_rr_open", new_callable=AsyncMock) as mock_push:
        await cb_create(cb, board_id="b")
        await asyncio.sleep(0.05)
        mock_push.assert_awaited_once()

    # 2. Clicking stale rr_shoot on finished game refreshes finished card with buttons instead of wiping text
    gid = russian_roulette_pvp.user_active_rr_game[p1]
    g = russian_roulette_pvp.active_rr_games[gid]
    g.update({
        "acceptor_id": p2,
        "state": "finished",
        "finished": True,
        "outcome": "shot",
        "winner_id": p1,
        "loser_id": p2,
        "payout": 190,
    })
    cb_shoot = _get_router_cb_handler(russian_roulette_pvp.router, "cb_rr_shoot")
    cb_s = MagicMock(spec=types.CallbackQuery)
    cb_s.from_user = MagicMock(id=p2)
    cb_s.data = f"rr_shoot:{gid}"
    cb_s.answer = AsyncMock()
    cb_s.bot = AsyncMock()
    cb_s.bot.edit_message_text = AsyncMock(return_value=True)
    cb_s.message = MagicMock(spec=types.Message)
    cb_s.message.chat = MagicMock(id=p2)
    cb_s.message.message_id = 1002
    await cb_shoot(cb_s)
    assert cb_s.bot.edit_message_text.await_count == 1
    rendered = cb_s.bot.edit_message_text.call_args.kwargs.get("text", "")
    rm = cb_s.bot.edit_message_text.call_args.kwargs.get("reply_markup")
    assert "ДУЭЛЬ ЗАВЕРШЕНА" in rendered
    assert rm is not None and "cas:hub" in _all_cbs(rm)


@pytest.mark.asyncio
async def test_watchdog_expired_escrowed_refund_wording(isolated_test_db):
    db = isolated_test_db
    p1, p2, p3 = 87401, 87402, 87403
    for uid in (p1, p2, p3):
        await add_user_global_balance(db, uid, "b", 1000)

    # Dice expired escrowed
    dice_duel_engine.active_dice_games.clear()
    dice_duel_engine.user_active_dice_game.clear()
    dice_duel_engine.user_last_dice_created.clear()
    ok_d, _, d_gid = await dice_duel_engine.create_dice_challenge("b", p1, 200)
    assert ok_d
    await deduct_user_global_balance(db, p1, "b", 200)
    dg = dice_duel_engine.active_dice_games[d_gid]
    dg["escrowed"] = True
    dg["created_ts"] = time.time() - dice_duel_engine.DICE_CHALLENGE_TIMEOUT_SEC - 10
    dg["broadcast_msgs"] = [(p1, 2001)]
    bot_d = AsyncMock()
    await dice_duel_engine.dice_watchdog_step(bot=bot_d)
    await asyncio.sleep(0)
    assert await get_user_global_balance(db, p1) == 1000
    assert "ставка возвращена" in bot_d.edit_message_text.call_args.kwargs.get("text", "")

    # RR expired escrowed
    russian_roulette_pvp.active_rr_games.clear()
    russian_roulette_pvp.user_active_rr_game.clear()
    ok_r, _, r_gid = await russian_roulette_pvp.create_rr_challenge("b", p2, 200)
    assert ok_r
    await deduct_user_global_balance(db, p2, "b", 200)
    rg = russian_roulette_pvp.active_rr_games[r_gid]
    rg["escrowed"] = True
    rg["created_ts"] = time.time() - russian_roulette_pvp.RR_CHALLENGE_TIMEOUT_SEC - 10
    rg["broadcast_msgs"] = [(p2, 2002)]
    bot_r = AsyncMock()
    await russian_roulette_pvp.rr_watchdog_step(bot=bot_r)
    await asyncio.sleep(0)
    assert await get_user_global_balance(db, p2) == 1000
    assert "ставка возвращена" in bot_r.edit_message_text.call_args.kwargs.get("text", "")

    # TTT expired escrowed
    ttt_engine.active_ttt_games.clear()
    ttt_engine.user_active_ttt_session.clear()
    ok_t, _, tg = await ttt_engine.create_ttt_challenge(None, -1001, "b", p3, 200)
    assert ok_t and tg
    await deduct_user_global_balance(db, p3, "b", 200)
    tg.escrowed = True
    tg.created_at = time.time() - ttt_engine.CHALLENGE_TIMEOUT_SECONDS - 10
    tg.broadcast_msgs = [(p3, 2003)]
    bot_t = AsyncMock()
    await ttt_engine.ttt_watchdog_step(bot=bot_t)
    await asyncio.sleep(0)
    assert await get_user_global_balance(db, p3) == 1000
    assert "ставка возвращена" in bot_t.edit_message_text.call_args.kwargs.get("text", "")
