# -*- coding: utf-8 -*-
"""Wave 29 targeted regression suite: casino dead-ends, roulette replay,
cb_economy_dice / dice_bet_ spinner & nav, callback.answer dedup/safety,
/wallet prof_ref & dynamic /pay fee, passport/dossier/pay cross-links.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import types
from aiogram.exceptions import TelegramBadRequest

import casino_engine
import main
from common.database import add_user_global_balance, get_user_global_balance
from common.pay_stats import get_pay_fee_quote
from common.referral_engine import REFERRAL_REWARD_REFERRER


def _all_cbs(kb) -> list[str]:
    return [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]


def _make_cb(user_id: int, data: str, chat_id: int | None = None) -> MagicMock:
    cb = MagicMock(spec=types.CallbackQuery)
    cb.data = data
    cb.from_user = SimpleNamespace(id=user_id, username="w29_anon", first_name="Anon", language_code="ru")
    cb.answer = AsyncMock(return_value=True)
    cb.bot = MagicMock()
    cb.bot.id = 888888
    msg = MagicMock(spec=types.Message)
    msg.chat = SimpleNamespace(id=chat_id or user_id, type="private")
    msg.message_id = 5501
    msg.photo = None
    msg.caption = None
    msg.text = "old"
    msg.edit_text = AsyncMock(return_value=msg)
    msg.edit_caption = AsyncMock(return_value=msg)
    msg.edit_media = AsyncMock(return_value=msg)
    msg.edit_reply_markup = AsyncMock(return_value=msg)
    msg.answer = AsyncMock(return_value=msg)
    cb.message = msg
    return cb


def _make_msg(user_id: int, text: str) -> MagicMock:
    msg = MagicMock(spec=types.Message)
    msg.from_user = SimpleNamespace(id=user_id, username="w29_anon", first_name="Anon", language_code="ru")
    msg.chat = SimpleNamespace(id=user_id, type="private")
    msg.message_id = 6601
    msg.text = text
    msg.caption = None
    msg.reply_to_message = None
    sent = SimpleNamespace(message_id=6602, chat=SimpleNamespace(id=user_id))
    msg.answer = AsyncMock(return_value=sent)
    msg.reply = AsyncMock(return_value=sent)
    msg.delete = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.id = 888888
    msg.bot.get_me = AsyncMock(return_value=SimpleNamespace(id=888888, username="tgach_bot"))
    return msg


def _assert_unique_cbs(kb) -> None:
    cbs = _all_cbs(kb)
    assert len(cbs) == len(set(cbs)), f"Duplicate callback_data found: {cbs}"


@pytest.mark.asyncio
async def test_blackjack_dead_end_exits_and_active_session_nav(isolated_test_db):
    db = isolated_test_db
    uid = 89001
    casino_engine.user_casino_last_action.pop(uid, None)
    casino_engine.active_bj_sessions.pop(uid, None)

    # 1. Active session already exists -> banner includes cas:hub & menu_main
    casino_engine.active_bj_sessions[uid] = {"busy": True, "bet": 100, "created_at": time.time()}
    try:
        with patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
            await main._start_blackjack_game(MagicMock(), uid, uid, "b", 100)
        mock_banner.assert_awaited_once()
        kb_act = mock_banner.call_args.kwargs["reply_markup"]
        assert kb_act is not None
        assert {"cas:hub", "menu_main"} <= set(_all_cbs(kb_act))
        _assert_unique_cbs(kb_act)
    finally:
        casino_engine.active_bj_sessions.pop(uid, None)

    # 2. Insufficient funds (10 <= balance < bet) -> actionable quick-exit buttons
    await add_user_global_balance(db, uid, "b", 50)
    casino_engine.user_casino_last_action.pop(uid, None)
    with patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        await main._start_blackjack_game(MagicMock(), uid, uid, "b", 100)
    mock_banner.assert_awaited_once()
    kb_nf = mock_banner.call_args.kwargs["reply_markup"]
    assert {"work_main_hub", "bonus_daily", "prof_ref", "bank_main_hub", "cas:bj:lobby:100", "menu_main"} <= set(_all_cbs(kb_nf))
    _assert_unique_cbs(kb_nf)

    # 3. deduct_user_global_balance race failure -> sends quick-exit banner instead of silent return
    casino_engine.user_casino_last_action.pop(uid, None)
    with patch("main.deduct_user_global_balance", new=AsyncMock(return_value=(False, 50))), \
         patch("main.get_user_global_balance", new=AsyncMock(return_value=500)), \
         patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        await main._start_blackjack_game(MagicMock(), uid, uid, "b", 100)
    mock_banner.assert_awaited_once()
    kb_race = mock_banner.call_args.kwargs["reply_markup"]
    assert {"work_main_hub", "bonus_daily", "prof_ref", "bank_main_hub", "menu_main"} <= set(_all_cbs(kb_race))
    assert uid not in casino_engine.active_bj_sessions


@pytest.mark.asyncio
async def test_slots_and_coinflip_insufficient_funds_quick_exits(isolated_test_db):
    db = isolated_test_db
    uid = 89002
    await add_user_global_balance(db, uid, "b", 50)

    casino_engine.user_casino_last_action.pop(uid, None)
    with patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        await main._run_slots_spin(MagicMock(), uid, uid, "b", 100)
    mock_banner.assert_awaited_once()
    kb_slots = mock_banner.call_args.kwargs["reply_markup"]
    assert {"work_main_hub", "bonus_daily", "prof_ref", "bank_main_hub", "cas:slots:lobby:100", "menu_main"} <= set(_all_cbs(kb_slots))
    _assert_unique_cbs(kb_slots)

    casino_engine.user_casino_last_action.pop(uid, None)
    with patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        await main._run_coinflip(MagicMock(), uid, uid, "b", 100, "heads")
    mock_banner.assert_awaited_once()
    kb_coin = mock_banner.call_args.kwargs["reply_markup"]
    assert {"work_main_hub", "bonus_daily", "prof_ref", "bank_main_hub", "cas:coin:lobby:100", "menu_main"} <= set(_all_cbs(kb_coin))
    _assert_unique_cbs(kb_coin)


@pytest.mark.asyncio
async def test_solo_roulette_no_funds_and_death_replay(isolated_test_db):
    db = isolated_test_db
    uid = 89003
    casino_engine.active_roulette_sessions.pop(uid, None)

    # 1. Insufficient funds (50 < 100) -> quick-exit keyboard
    await add_user_global_balance(db, uid, "b", 50)
    with patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        await main._run_russian_roulette_shot(MagicMock(), uid, uid, "b", 100)
    kb_nf = mock_banner.call_args.kwargs["reply_markup"]
    assert {"work_main_hub", "bonus_daily", "prof_ref", "bank_main_hub", "cas:roulette:lobby:100", "menu_main"} <= set(_all_cbs(kb_nf))
    _assert_unique_cbs(kb_nf)

    # 2. Death shot -> replay button + double when affordable
    await add_user_global_balance(db, uid, "b", 950)  # total 1000
    with patch("casino_engine.random.randint", return_value=1), \
         patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        await main._run_russian_roulette_shot(MagicMock(), uid, uid, "b", 100)
    kb_death = mock_banner.call_args.kwargs["reply_markup"]
    cbs_death = set(_all_cbs(kb_death))
    assert {"cas:roulette:shoot:100", "cas:roulette:shoot:200", "cas:roulette:lobby:100", "cas:hub", "menu_main"} <= cbs_death
    _assert_unique_cbs(kb_death)


@pytest.mark.asyncio
async def test_cb_casino_handler_no_double_answer_and_roulette_cashout_replay(isolated_test_db):
    db = isolated_test_db
    uid = 89004
    await add_user_global_balance(db, uid, "b", 500)

    # 1. cas:menu:balance -> exactly ONE callback.answer call
    cb_bal = _make_cb(uid, "cas:menu:balance")
    await main.cb_casino_handler(cb_bal, board_id="b")
    assert cb_bal.answer.await_count == 1

    # 2. cas:bj:start on cooldown -> exactly ONE callback.answer call
    casino_engine.user_casino_last_action[uid] = time.time()
    cb_bj = _make_cb(uid, "cas:bj:start:100")
    await main.cb_casino_handler(cb_bj, board_id="b")
    assert cb_bj.answer.await_count == 1
    assert cb_bj.answer.await_args.kwargs.get("show_alert") is True

    # 3. cas:slots:lobby when query is too old -> must not raise
    cb_old = _make_cb(uid, "cas:slots:lobby:100")
    cb_old.answer = AsyncMock(side_effect=TelegramBadRequest(method="answerCallbackQuery", message="Bad Request: query is too old"))
    await main.cb_casino_handler(cb_old, board_id="b")

    # 4. cas:roulette:cashout -> replay button + honest post-tax toast
    casino_engine.active_roulette_sessions[uid] = {"bet": 5000, "current_mult": 5.0, "streak": 5}
    cb_co = _make_cb(uid, "cas:roulette:cashout:5000")
    with patch("main.calculate_win_tax", return_value=(2000, 18000)):
        await main.cb_casino_handler(cb_co, board_id="b")
    assert cb_co.message.edit_text.await_count == 1
    kb_co = cb_co.message.edit_text.call_args.kwargs["reply_markup"]
    cbs_co = set(_all_cbs(kb_co))
    assert {"cas:roulette:shoot:5000", "cas:roulette:lobby:5000", "cas:hub", "menu_main"} <= cbs_co
    _assert_unique_cbs(kb_co)
    # Toast reports post-tax actual_payout (5000 + 18000 = 23000), not gross 25000
    assert cb_co.answer.await_count == 1
    assert "23000" in cb_co.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_economy_dice_navigation_and_quick_bet_answers_callback(isolated_test_db):
    db = isolated_test_db
    uid = 89005

    # 1. cb_economy_dice with 0 balance -> nav + quick exits + honest threshold
    cb_menu = _make_cb(uid, "economy_dice")
    await main.cb_economy_dice(cb_menu, board_id="b")
    cb_menu.answer.assert_awaited_once()
    kb_menu = cb_menu.message.edit_text.call_args.kwargs["reply_markup"]
    txt_menu = cb_menu.message.edit_text.call_args.kwargs["text"]
    assert "≥ 60" in txt_menu
    assert {"dice_bet_25", "dice_bet_all", "cas:menu:dice", "cas:hub", "work_main_hub", "bonus_daily", "menu_main"} <= set(_all_cbs(kb_menu))
    _assert_unique_cbs(kb_menu)

    # 2. cb_dice_bet_quick on success -> ALWAYS calls callback.answer (no spinner hang) + nav buttons
    await add_user_global_balance(db, uid, "b", 100)
    casino_engine.user_casino_last_action.pop(uid, None)
    cb_bet = _make_cb(uid, "dice_bet_25")
    with patch("main.random.randint", return_value=70), \
         patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        await main.cb_dice_bet_quick(cb_bet, board_id="b")
    assert cb_bet.answer.await_count == 1
    kb_res = mock_banner.call_args.kwargs["reply_markup"]
    assert {"dice_bet_25", "economy_dice", "cas:menu:dice", "cas:hub", "menu_main"} <= set(_all_cbs(kb_res))
    _assert_unique_cbs(kb_res)
    assert await get_user_global_balance(db, uid) == 125

    # 3. cb_dice_bet_quick on insufficient funds -> single alert answer
    uid_broke = 89006
    cb_broke = _make_cb(uid_broke, "dice_bet_100")
    await main.cb_dice_bet_quick(cb_broke, board_id="b")
    assert cb_broke.answer.await_count == 1
    assert cb_broke.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["ru", "en"])
async def test_cmd_wallet_prof_ref_dynamic_fee_and_owner(isolated_test_db, lang):
    db = isolated_test_db
    uid = 89010 if lang == "ru" else 89011
    await add_user_global_balance(db, uid, "b", 1500)
    msg = _make_msg(uid, "/wallet")

    with patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner:
        mock_banner.return_value = SimpleNamespace(message_id=7701 if lang == "ru" else 7702, chat=SimpleNamespace(id=uid))
        await main.cmd_wallet(msg, board_id="b", stream=lang)

    mock_banner.assert_awaited_once()
    caption = mock_banner.call_args.kwargs["caption"]
    kb = mock_banner.call_args.kwargs["reply_markup"]
    cbs = _all_cbs(kb)
    _assert_unique_cbs(kb)
    assert len(caption) <= 1024
    assert {"prof_ref", "bank_main_hub", "prof_card", "casino_main_hub", "work_main_hub", "start_withdrawal", "scam_rates"} <= set(cbs)
    assert any(btn.switch_inline_query for row in kb.inline_keyboard for btn in row)
    bonus_str = f"{int(REFERRAL_REWARD_REFERRER):,}"
    assert any(btn.callback_data == "prof_ref" and bonus_str in btn.text for row in kb.inline_keyboard for btn in row)
    assert "/pay" in caption
    q = get_pay_fee_quote(0)
    assert "2–7%" in caption
    assert f"{int(round(q.effective_pct))}%" in caption or str(q.effective_pct).replace(".", ",") in caption
    assert main._MENU_MESSAGE_OWNERS.get((uid, 7701 if lang == "ru" else 7702)) == uid


@pytest.mark.asyncio
async def test_cb_start_withdrawal_answers_callback(isolated_test_db):
    db = isolated_test_db
    uid_rich = 89020
    uid_poor = 89021
    await add_user_global_balance(db, uid_rich, "b", 500)

    cb_ok = _make_cb(uid_rich, "start_withdrawal")
    fsm_ok = MagicMock()
    fsm_ok.set_state = AsyncMock()
    with patch("main._render_shop_subview", new_callable=AsyncMock):
        await main.cb_start_withdrawal(cb_ok, state=fsm_ok, board_id="b")
    cb_ok.answer.assert_awaited_once()

    cb_low = _make_cb(uid_poor, "start_withdrawal")
    fsm_low = MagicMock()
    fsm_low.set_state = AsyncMock()
    await main.cb_start_withdrawal(cb_low, state=fsm_low, board_id="b")
    cb_low.answer.assert_awaited_once()
    assert cb_low.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_cmd_pay_and_cmd_dossier_insufficient_funds_buttons(isolated_test_db):
    db = isolated_test_db
    uid_sender = 89030
    uid_target = 89031
    await add_user_global_balance(db, uid_sender, "b", 100)
    await add_user_global_balance(db, uid_target, "b", 100)

    # /pay insufficient funds
    msg_pay = _make_msg(uid_sender, "/pay 500")
    msg_pay.reply_to_message = MagicMock()
    with patch("main.get_author_id_by_reply", new=AsyncMock(return_value=uid_target)):
        await main.cmd_pay(msg_pay, board_id="b")
    msg_pay.reply.assert_awaited_once()
    kb_pay = msg_pay.reply.await_args.kwargs["reply_markup"]
    assert {"work_main_hub", "prof_ref", "prof_wallet", "bonus_daily"} <= set(_all_cbs(kb_pay))
    _assert_unique_cbs(kb_pay)

    # /dossier insufficient funds
    msg_dos = _make_msg(uid_sender, "/dossier")
    await main.cmd_dossier(msg_dos, board_id="b")
    msg_dos.answer.assert_awaited_once()
    kb_dos = msg_dos.answer.await_args.kwargs["reply_markup"]
    assert {"work_main_hub", "casino_main_hub", "prof_ref", "prof_wallet"} <= set(_all_cbs(kb_dos))
    _assert_unique_cbs(kb_dos)


@pytest.mark.asyncio
async def test_passport_and_prof_card_use_dynamic_referral_reward(isolated_test_db):
    uid = 89040
    msg = _make_msg(uid, "/passport")
    fake_bonus = 33333.0
    with patch("common.referral_engine.REFERRAL_REWARD_REFERRER", fake_bonus), \
         patch("stats_generator.generate_user_stats_card", return_value=(None, "stats")):
        await main.cmd_passport(msg, board_id="b")
    kb_p = msg.answer.await_args.kwargs["reply_markup"]
    assert any(btn.callback_data == "prof_ref" and "33,333" in btn.text for row in kb_p.inline_keyboard for btn in row)

    cb = _make_cb(uid, "prof_card")
    with patch("common.referral_engine.REFERRAL_REWARD_REFERRER", fake_bonus), \
         patch("stats_generator.generate_user_stats_card", return_value=(MagicMock(getvalue=lambda: b"png"), "stats")):
        await main.cb_prof_card(cb, board_id="b")
    assert cb.message.edit_media.await_count == 1
    kb_c = cb.message.edit_media.await_args.kwargs["reply_markup"]
    assert any(btn.callback_data == "prof_ref" and "33,333" in btn.text for row in kb_c.inline_keyboard for btn in row)
