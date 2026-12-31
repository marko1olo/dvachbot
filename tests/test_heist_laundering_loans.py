# -*- coding: utf-8 -*-
"""
tests/test_heist_laundering_loans.py — Unit & Integration Test Suite for
Heist Event, Dirty Money Laundering & Loan Shark Engine.
"""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
import aiosqlite

import common.config
import common.database
import common.db_pool

from heist_and_loan_engine import (
    heist_loan_router,
    get_user_active_items,
    save_user_active_items,
    process_money_laundering,
    count_user_combat_gear,
    calculate_heist_win_chance,
    HeistLobby,
    active_heist_lobbies,
    chat_active_heist,
    build_heist_keyboard,
    resolve_heist,
    check_and_apply_loan_penalty,
    garnish_wages_for_loan,
    process_borrow_loan,
    process_repay_debt,
    cb_heist_join,
    cb_heist_start,
    cmd_money_laundering,
    cmd_start_heist,
    cmd_loan,
    cmd_paydebt,
    build_loan_keyboard,
    format_loan_menu_text,
    build_launder_keyboard,
    format_launder_menu_text,
    cb_loan_hub,
    cb_loan_take_preset,
    cb_loan_paydebt_full,
    cb_launder_hub,
    cb_launder_do_all,
    cb_launder_do_half,
)
from common.criminal_phrases import (
    HEIST_WIN_PHRASES,
    HEIST_LOSE_PHRASES,
    LOAN_PAKHOM_COLLECTOR_PHRASES,
    LAUNDER_WASHER_PHRASES,
)
from help_text import (
    get_help_hub_page,
    HELP_HUB_PAGES_RU,
    HELP_HUB_PAGES_EN,
    HELP_HUB_PAGES_JP,
)


@pytest.fixture(autouse=True)
def clear_heist_lobbies():
    active_heist_lobbies.clear()
    chat_active_heist.clear()
    yield
    active_heist_lobbies.clear()
    chat_active_heist.clear()


# =============================================================================
# SYSTEM 1: MONEY LAUNDERING TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_launder_zero_or_negative_dirty_balance(isolated_test_db):
    db = isolated_test_db
    user_id = 1001
    active_items = {"dirty_balance": 0.0}

    success, msg, data = await process_money_laundering(db, user_id, "all", active_items=active_items)
    assert success is False
    assert "У тебя нет меченых шекелей" in msg
    assert data["dirty_balance"] == 0.0


@pytest.mark.asyncio
async def test_launder_full_amount_70_30_split(isolated_test_db):
    db = isolated_test_db
    user_id = 1002
    board_id = "b"

    # Setup 100,000 dirty balance
    active_items = {"dirty_balance": 100_000.0}
    await save_user_active_items(db, user_id, active_items, board_id)

    fund_before = await common.database.get_abu_fund_total(db)
    bal_before = await common.database.get_user_global_balance(db, user_id)

    success, msg, data = await process_money_laundering(db, user_id, "all", board_id=board_id)
    assert success is True

    # 30% fee, 70% clean
    assert data["amount_laundered"] == 100_000
    assert data["clean"] == 70_000
    assert data["fee"] == 30_000
    assert data["remaining_dirty"] == 0.0

    # Verify message matches specification
    assert "ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ" in msg
    assert "30% (30,000 ₪) отжато на яхту" in msg
    assert "70,000 ₪ легли в карман чистыми белыми купюрами" in msg

    # Verify DB balances
    fund_after = await common.database.get_abu_fund_total(db)
    bal_after = await common.database.get_user_global_balance(db, user_id)
    assert fund_after - fund_before == 30_000.0
    assert bal_after - bal_before == 70_000.0

    # Verify active_items updated in DB
    updated_items = await get_user_active_items(db, user_id, board_id)
    assert updated_items.get("dirty_balance") == 0.0


@pytest.mark.asyncio
async def test_launder_partial_amount(isolated_test_db):
    db = isolated_test_db
    user_id = 1003
    board_id = "b"

    active_items = {"dirty_balance": 50_000.0}
    await save_user_active_items(db, user_id, active_items, board_id)

    fund_before = await common.database.get_abu_fund_total(db)
    bal_before = await common.database.get_user_global_balance(db, user_id)

    # Launder 20,000 out of 50,000
    success, msg, data = await process_money_laundering(db, user_id, "20000", board_id=board_id)
    assert success is True
    assert data["amount_laundered"] == 20_000
    assert data["clean"] == 14_000  # 70%
    assert data["fee"] == 6_000     # 30%
    assert data["remaining_dirty"] == 30_000.0

    fund_after = await common.database.get_abu_fund_total(db)
    bal_after = await common.database.get_user_global_balance(db, user_id)
    assert fund_after - fund_before == 6_000.0
    assert bal_after - bal_before == 14_000.0

    updated_items = await get_user_active_items(db, user_id, board_id)
    assert updated_items.get("dirty_balance") == 30_000.0


@pytest.mark.asyncio
async def test_launder_more_than_dirty_balance(isolated_test_db):
    db = isolated_test_db
    user_id = 1004
    active_items = {"dirty_balance": 10_000.0}

    success, msg, data = await process_money_laundering(db, user_id, 25_000, active_items=active_items)
    assert success is False
    assert "нет столько меченых шекелей" in msg
    assert active_items["dirty_balance"] == 10_000.0


@pytest.mark.asyncio
async def test_launder_invalid_amount_spec(isolated_test_db):
    db = isolated_test_db
    user_id = 1005
    active_items = {"dirty_balance": 10_000.0}

    success, msg, _ = await process_money_laundering(db, user_id, "непонятно_что", active_items=active_items)
    assert success is False
    assert "корректную сумму" in msg


# =============================================================================
# SYSTEM 2: BANK ARMORED TRUCK HEIST TESTS
# =============================================================================

def test_heist_combat_math_gear_scaling():
    # Base chance without gear = 45% (0.45)
    chance_0 = calculate_heist_win_chance([{}, {}])
    assert chance_0 == 0.45

    # 1 gear item (+5%) = 50% (0.50)
    crew_gear_1 = [{"equipped_weapon": "shit_gun"}, {}]
    assert calculate_heist_win_chance(crew_gear_1) == 0.50

    # 4 gear items (+20%) = 65% (0.65)
    crew_gear_4 = [
        {"equipped_weapon": "shit_gun", "equipped_armor": "body_armor"},
        {"combat_gear_count": 2}
    ]
    assert calculate_heist_win_chance(crew_gear_4) == 0.65

    # 6 gear items (+30%) = 75% (0.75) (Max cap)
    crew_gear_6 = [{"combat_gear_count": 6}]
    assert calculate_heist_win_chance(crew_gear_6) == 0.75

    # 10 gear items -> capped at 75% (0.75)
    crew_gear_10 = [{"combat_gear_count": 10}]
    assert calculate_heist_win_chance(crew_gear_10) == 0.75


def test_heist_lobby_creation_and_keyboard():
    lobby = HeistLobby(
        lobby_id="test_heist_1",
        chat_id=12345,
        initiator_id=2001,
        initiator_name="Анон Главать",
        board_id="b"
    )
    assert len(lobby.participants) == 1
    assert lobby.status == "open"

    # Verify initial button is [🦹 Вступить в банду (1/4)]
    kb = build_heist_keyboard(lobby)
    btn = kb.inline_keyboard[0][0]
    assert "Вступить в банду (1/4)" in btn.text
    assert btn.callback_data == "heist_join:test_heist_1"
    # No start button yet (needs >= 2 participants)
    assert len(kb.inline_keyboard) == 1

    # Add second participant
    lobby.participants.append(2002)
    lobby.participant_names[2002] = "Анон Стрелок"
    kb2 = build_heist_keyboard(lobby)
    assert "Вступить в банду (2/4)" in kb2.inline_keyboard[0][0].text
    # Start button is now visible
    assert len(kb2.inline_keyboard) == 2
    assert "Начать налёт сейчас" in kb2.inline_keyboard[1][0].text


@pytest.mark.asyncio
async def test_heist_crew_size_requirement_cancel(isolated_test_db):
    db = isolated_test_db
    lobby_id = "test_heist_cancel"
    lobby = HeistLobby(
        lobby_id=lobby_id,
        chat_id=10001,
        initiator_id=2001,
        initiator_name="Одинокий Сыч",
        board_id="b"
    )
    active_heist_lobbies[lobby_id] = lobby

    # Only 1 participant -> heist cancelled
    res = await resolve_heist(lobby_id, db=db)
    assert res["status"] == "cancelled"
    assert res["reason"] == "not_enough_participants"


@pytest.mark.asyncio
async def test_heist_win_outcome_dirty_balance_split_and_stars(isolated_test_db):
    db = isolated_test_db
    board_id = "b"
    crew = [3001, 3002, 3003]

    # Initialize participants
    for uid in crew:
        await save_user_active_items(db, uid, {"dirty_balance": 0.0, "wanted_stars": 0, "bounty": 0}, board_id)

    lobby_id = "test_heist_win"
    lobby = HeistLobby(
        lobby_id=lobby_id,
        chat_id=10002,
        initiator_id=crew[0],
        initiator_name="Главарь",
        board_id=board_id
    )
    lobby.participants = list(crew)
    for uid in crew:
        lobby.participant_names[uid] = f"Боец {uid}"
    active_heist_lobbies[lobby_id] = lobby

    # Force win with 600,000 loot pool (200,000 per member)
    res = await resolve_heist(lobby_id, db=db, force_win=True, custom_loot_pool=600_000)
    assert res["status"] == "won"
    assert res["loot_pool"] == 600_000
    assert res["per_member"] == 200_000

    # Verify each member got dirty_balance, +2 wanted stars, +10,000 bounty
    for uid in crew:
        items = await get_user_active_items(db, uid, board_id)
        assert items["dirty_balance"] == 200_000.0
        assert items["wanted_stars"] == 2
        assert items["bounty"] == 10_000


@pytest.mark.asyncio
async def test_heist_loss_outcome_mute_and_fine(isolated_test_db):
    db = isolated_test_db
    board_id = "b"
    p1 = 4001
    p2 = 4002

    # Give clean balances: p1 = 10,000 ₪, p2 = 20,000 ₪
    await common.database.add_user_global_balance(db, p1, board_id, 10_000.0)
    await common.database.add_user_global_balance(db, p2, board_id, 20_000.0)
    await save_user_active_items(db, p1, {}, board_id)
    await save_user_active_items(db, p2, {}, board_id)

    fund_before = await common.database.get_abu_fund_total(db)

    lobby_id = "test_heist_loss"
    lobby = HeistLobby(
        lobby_id=lobby_id,
        chat_id=10003,
        initiator_id=p1,
        initiator_name="Неудачник 1",
        board_id=board_id
    )
    lobby.participants = [p1, p2]
    lobby.participant_names[p1] = "Неудачник 1"
    lobby.participant_names[p2] = "Неудачник 2"
    active_heist_lobbies[lobby_id] = lobby

    # Force lose
    res = await resolve_heist(lobby_id, db=db, force_win=False)
    assert res["status"] == "lost"

    # Verify 15% fine confiscation
    # 15% of 10,000 = 1,500
    # 15% of 20,000 = 3,000
    bal_p1 = await common.database.get_user_global_balance(db, p1)
    bal_p2 = await common.database.get_user_global_balance(db, p2)
    assert bal_p1 == 8_500.0
    assert bal_p2 == 17_000.0

    # Verify Abu Fund received the confiscated fines (1500 + 3000 = 4500)
    fund_after = await common.database.get_abu_fund_total(db)
    assert fund_after - fund_before == 4_500.0

    # Verify both participants are muted in Mutes table
    now_ts = time.time()
    for uid in (p1, p2):
        async with db.execute(
            "SELECT expires_at FROM Mutes WHERE user_id = ? AND mute_type = 'mute'",
            (uid,)
        ) as cur:
            row = await cur.fetchone()
            assert row is not None
            assert row[0] > now_ts + 3000  # ~3600 seconds


# =============================================================================
# SYSTEM 3: LOAN SHARK / MICROLOAN TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_loan_borrow_constraints(isolated_test_db):
    db = isolated_test_db
    board_id = "b"
    uid = 5001

    # 1. Clean balance > 500 ₪ is rejected
    await common.database.add_user_global_balance(db, uid, board_id, 800.0)
    ok, err_msg, _ = await process_borrow_loan(db, uid, 1000, board_id=board_id)
    assert ok is False
    assert "балансом до 500 ₪" in err_msg

    # 2. Set balance to 200 ₪ -> eligible!
    await common.database.deduct_user_global_balance(db, uid, board_id, 600.0)

    # Invalid amount: < 500 ₪
    ok, err_msg, _ = await process_borrow_loan(db, uid, 400, board_id=board_id)
    assert ok is False
    assert "500 ₪" in err_msg and "5,000 ₪" in err_msg

    # Invalid amount: > 5000 ₪
    ok, err_msg, _ = await process_borrow_loan(db, uid, 6000, board_id=board_id)
    assert ok is False
    assert "500 ₪" in err_msg and "5,000 ₪" in err_msg

    # 3. Valid loan borrow: 1,000 ₪
    now = time.time()
    ok, contract_msg, data = await process_borrow_loan(db, uid, 1000, board_id=board_id)
    assert ok is True
    assert data["amount"] == 1000
    assert data["owed"] == 1200  # 20% flat interest
    assert data["due_at"] >= now + 86300

    # User clean balance should now be 200 + 1000 = 1200
    bal = await common.database.get_user_global_balance(db, uid)
    assert bal == 1200.0

    # Check active_items in DB
    items = await get_user_active_items(db, uid, board_id)
    assert items["loan_amount"] == 1000
    assert items["loan_owed"] == 1200
    assert items["is_defaulter"] is False

    # 4. Attempting to borrow again while loan is active is rejected
    ok2, err2, _ = await process_borrow_loan(db, uid, 1000, board_id=board_id)
    assert ok2 is False
    assert "прошлый долг не закрыл" in err2


@pytest.mark.asyncio
async def test_loan_paydebt_on_time_success(isolated_test_db):
    db = isolated_test_db
    board_id = "b"
    uid = 5002

    # User borrows 2,000 ₪ -> owes 2,400 ₪
    await process_borrow_loan(db, uid, 2000, board_id=board_id)

    # Give user extra shekels to be able to pay (total balance 3,000 ₪)
    await common.database.add_user_global_balance(db, uid, board_id, 1000.0)
    bal_before = await common.database.get_user_global_balance(db, uid)
    assert bal_before == 3000.0

    # Repay
    ok, msg, data = await process_repay_debt(db, uid, board_id=board_id)
    assert ok is True
    assert data["repaid"] == 2400
    assert data["credit_rating"] == 110  # Increased rating
    assert "ПАХОМ ДОВОЛЕН" in msg

    # Balance after repayment: 3000 - 2400 = 600
    bal_after = await common.database.get_user_global_balance(db, uid)
    assert bal_after == 600.0

    # Debt cleared
    items = await get_user_active_items(db, uid, board_id)
    assert items["loan_owed"] == 0
    assert items["is_defaulter"] is False


@pytest.mark.asyncio
async def test_loan_paydebt_insufficient_funds(isolated_test_db):
    db = isolated_test_db
    board_id = "b"
    uid = 5003

    # User owes 1,200 ₪ but only has 1,000 ₪
    await process_borrow_loan(db, uid, 1000, board_id=board_id)

    # Repay fails
    ok, msg, _ = await process_repay_debt(db, uid, board_id=board_id)
    assert ok is False
    assert "недостаточно шекелей" in msg

    items = await get_user_active_items(db, uid, board_id)
    assert items["loan_owed"] == 1200


def test_loan_overdue_default_enforcement_and_harassment():
    now = time.time()
    # Loan due 1 hour ago
    active_items = {
        "loan_amount": 1000,
        "loan_owed": 1200,
        "loan_due_at": now - 3600,
        "is_defaulter": False
    }

    is_penalized, harassment_text = check_and_apply_loan_penalty(active_items, current_time=now)
    assert is_penalized is True
    assert active_items["is_defaulter"] is True
    assert "Счётчик тикает, чепуха!" in harassment_text
    assert "Пахом прислал коллекторов" in harassment_text
    assert "75% зарплаты на /work" in harassment_text


def test_loan_wage_garnishment_calculation():
    now = time.time()
    active_items = {
        "loan_amount": 2000,
        "loan_owed": 2400,
        "loan_due_at": now - 100,
        "is_defaulter": True
    }

    # Worker earns 1,000 ₪ on /work
    # 75% garnished = 750 ₪
    # Net wage to user = 250 ₪
    # Remaining debt = 2400 - 750 = 1650 ₪
    net_wage, garnished, notice = garnish_wages_for_loan(active_items, wage=1000.0, current_time=now)
    assert garnished == 750.0
    assert net_wage == 250.0
    assert active_items["loan_owed"] == 1650.0
    assert active_items["is_defaulter"] is True
    assert "КОЛЛЕКТОРЫ ПАХОМА ОТОБРАЛИ 750 ₪" in notice

    # Next job: earns 3,000 ₪
    # 75% of 3000 is 2250, but remaining debt is only 1650!
    # Withheld caps at 1650!
    # Net wage = 3000 - 1650 = 1350 ₪
    net_wage_2, garnished_2, notice_2 = garnish_wages_for_loan(active_items, wage=3000.0, current_time=now)
    assert garnished_2 == 1650.0
    assert net_wage_2 == 1350.0
    assert active_items["loan_owed"] == 0.0
    assert active_items["is_defaulter"] is False  # Debt cleared!
    assert "Долг полностью погашен" in notice_2


# =============================================================================
# INTEGRATION & HANDLER CALLBACK TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_heist_join_callback_flow(isolated_test_db):
    db = isolated_test_db
    lobby_id = "test_cb_heist"
    lobby = HeistLobby(
        lobby_id=lobby_id,
        chat_id=123,
        initiator_id=9001,
        initiator_name="Капитан",
        board_id="b"
    )
    active_heist_lobbies[lobby_id] = lobby

    # User 9002 clicks Join
    cb = MagicMock()
    cb.data = f"heist_join:{lobby_id}"
    cb.from_user = MagicMock()
    cb.from_user.id = 9002
    cb.from_user.full_name = "Стрелок 9002"
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()

    await cb_heist_join(cb)
    cb.answer.assert_called_with("🦹 Ты вступил в банду налётчиков!", show_alert=False)
    assert 9002 in lobby.participants
    assert len(lobby.participants) == 2


@pytest.mark.asyncio
async def test_heist_start_callback_only_initiator(isolated_test_db):
    lobby_id = "test_start_heist"
    lobby = HeistLobby(
        lobby_id=lobby_id,
        chat_id=123,
        initiator_id=9001,
        initiator_name="Капитан",
        board_id="b"
    )
    lobby.participants = [9001, 9002]
    active_heist_lobbies[lobby_id] = lobby

    # Non-initiator clicks start -> rejected
    cb_intruder = MagicMock()
    cb_intruder.data = f"heist_start:{lobby_id}"
    cb_intruder.from_user.id = 9002
    cb_intruder.answer = AsyncMock()

    await cb_heist_start(cb_intruder)
    cb_intruder.answer.assert_called_with("Только главарь банды может дать команду на штурм!", show_alert=True)


@pytest.mark.asyncio
async def test_cmd_money_laundering_handler(isolated_test_db):
    db = isolated_test_db
    user_id = 9501
    await save_user_active_items(db, user_id, {"dirty_balance": 50_000.0}, "b")

    msg = MagicMock()
    msg.from_user.id = user_id
    msg.text = "/launder all"
    msg.reply = AsyncMock()

    await cmd_money_laundering(msg)
    msg.reply.assert_called_once()
    reply_text = msg.reply.call_args[0][0]
    assert "ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ" in reply_text
    assert "35,000 ₪ легли в карман чистыми" in reply_text


@pytest.mark.asyncio
async def test_cmd_start_heist_handler(isolated_test_db):
    db = isolated_test_db
    user_id = 9502

    msg = MagicMock()
    msg.from_user.id = user_id
    msg.from_user.full_name = "Анон Бандит"
    msg.chat.id = 777123
    msg.bot = MagicMock()
    sent_msg = MagicMock()
    sent_msg.message_id = 45678
    msg.reply = AsyncMock(return_value=sent_msg)

    await cmd_start_heist(msg)
    msg.reply.assert_called_once()
    reply_text = msg.reply.call_args[0][0]
    assert "НАЛЁТ НА ИНКАССАТОРСКИЙ БРОНЕВИК АБУ" in reply_text
    kb = msg.reply.call_args[1]["reply_markup"]
    assert "Вступить в банду (1/4)" in kb.inline_keyboard[0][0].text

    # Cancel timer task in lobby to prevent dangling task
    lid = chat_active_heist.get(777123)
    if lid and lid in active_heist_lobbies:
        lobby = active_heist_lobbies[lid]
        if lobby.timer_task:
            lobby.timer_task.cancel()


@pytest.mark.asyncio
async def test_cmd_loan_handler(isolated_test_db):
    db = isolated_test_db
    user_id = 9503

    msg = MagicMock()
    msg.from_user.id = user_id
    msg.text = "/loan 1000"
    msg.reply = AsyncMock()

    await cmd_loan(msg)
    msg.reply.assert_called_once()
    reply_text = msg.reply.call_args[0][0]
    assert "БЫСТРОШЕКЕЛЬ ПАХОМА" in reply_text
    assert "1,200 ₪" in reply_text


@pytest.mark.asyncio
async def test_cmd_paydebt_handler(isolated_test_db):
    db = isolated_test_db
    user_id = 9504

    # Borrow first
    await process_borrow_loan(db, user_id, 1000, board_id="b")
    # Add balance to repay
    await common.database.add_user_global_balance(db, user_id, "b", 500.0)

    msg = MagicMock()
    msg.from_user.id = user_id
    msg.text = "/paydebt"
    msg.reply = AsyncMock()

    await cmd_paydebt(msg)
    msg.reply.assert_called_once()
    reply_text = msg.reply.call_args[0][0]
    assert "ПАХОМ ДОВОЛЕН" in reply_text
    assert "1,200 ₪" in reply_text



# =============================================================================
# SYSTEM 4: PHRASE INTEGRATION, INTERACTIVE MENUS & MULTILINGUAL HELP TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_launder_washer_phrase_integration(isolated_test_db):
    """
    Verifies that money laundering confirmation incorporates a phrase from LAUNDER_WASHER_PHRASES.
    """
    db = isolated_test_db
    user_id = 7001
    board_id = "b"

    active_items = {"dirty_balance": 10_000.0}
    await save_user_active_items(db, user_id, active_items, board_id)

    success, msg, data = await process_money_laundering(db, user_id, "all", board_id=board_id)
    assert success is True
    assert "washer_flavor" in data
    assert data["washer_flavor"] in LAUNDER_WASHER_PHRASES
    assert data["washer_flavor"] in msg


@pytest.mark.asyncio
async def test_heist_battle_phrases_integration(isolated_test_db):
    """
    Verifies that heist battle resolutions pick random phrases from HEIST_WIN_PHRASES and HEIST_LOSE_PHRASES.
    """
    db = isolated_test_db
    board_id = "b"
    crew = [7002, 7003]
    for uid in crew:
        await save_user_active_items(db, uid, {}, board_id)
        await common.database.add_user_global_balance(db, uid, board_id, 5000.0)

    # 1. Victory phrase
    lid_win = "test_heist_win_phrase"
    lobby_win = HeistLobby(lid_win, 9091, crew[0], "Cap", board_id)
    lobby_win.participants = list(crew)
    for uid in crew:
        lobby_win.participant_names[uid] = f"Fighter {uid}"
    active_heist_lobbies[lid_win] = lobby_win

    res_win = await resolve_heist(lid_win, db=db, force_win=True)
    assert res_win["status"] == "won"
    assert "win_phrase" in res_win
    assert res_win["win_phrase"] in HEIST_WIN_PHRASES

    # 2. Defeat phrase
    lid_lose = "test_heist_lose_phrase"
    lobby_lose = HeistLobby(lid_lose, 9092, crew[0], "Cap", board_id)
    lobby_lose.participants = list(crew)
    for uid in crew:
        lobby_lose.participant_names[uid] = f"Fighter {uid}"
    active_heist_lobbies[lid_lose] = lobby_lose

    res_lose = await resolve_heist(lid_lose, db=db, force_win=False)
    assert res_lose["status"] == "lost"
    assert "lose_phrase" in res_lose
    assert res_lose["lose_phrase"] in HEIST_LOSE_PHRASES


def test_loan_collector_phrase_integration():
    """
    Verifies that overdue loan harassment text incorporates phrases from LOAN_PAKHOM_COLLECTOR_PHRASES.
    """
    now = time.time()
    active_items = {
        "loan_amount": 1000,
        "loan_owed": 1200,
        "loan_due_at": now - 3600,
        "is_defaulter": False
    }

    is_penalized, harassment_text = check_and_apply_loan_penalty(active_items, current_time=now)
    assert is_penalized is True
    assert any(phrase in harassment_text for phrase in LOAN_PAKHOM_COLLECTOR_PHRASES)


@pytest.mark.asyncio
async def test_cmd_launder_interactive_menu_and_callbacks(isolated_test_db):
    """
    Tests interactive laundering menu when /launder is called without args,
    as well as callbacks launder_hub, launder_do_all, and launder_do_half.
    """
    db = isolated_test_db
    user_id = 7004
    board_id = "b"

    # 1. No dirty balance -> rejection
    await save_user_active_items(db, user_id, {"dirty_balance": 0.0}, board_id)
    msg = MagicMock()
    msg.from_user.id = user_id
    msg.text = "/launder"
    msg.reply = AsyncMock()
    await cmd_money_laundering(msg)
    msg.reply.assert_called_once()
    assert "У тебя нет меченых шекелей" in msg.reply.call_args[0][0]

    # 2. Give 40,000 dirty balance -> shows menu card with buttons
    await save_user_active_items(db, user_id, {"dirty_balance": 40_000.0}, board_id)
    msg2 = MagicMock()
    msg2.from_user.id = user_id
    msg2.text = "/launder"
    msg2.reply = AsyncMock()
    await cmd_money_laundering(msg2)
    msg2.reply.assert_called_once()
    reply_text = msg2.reply.call_args[0][0]
    kb = msg2.reply.call_args[1]["reply_markup"]

    assert "ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ" in reply_text
    assert "40,000 ₪" in reply_text
    assert "30% налог" in reply_text
    assert len(kb.inline_keyboard) == 3
    assert kb.inline_keyboard[0][0].callback_data == "launder_do_all"
    assert kb.inline_keyboard[1][0].callback_data == "launder_do_half"
    assert kb.inline_keyboard[2][0].callback_data == "bank_main_hub"

    # 3. Test callback launder_hub
    cb_hub = MagicMock()
    cb_hub.from_user.id = user_id
    cb_hub.data = "launder_hub"
    cb_hub.answer = AsyncMock()
    cb_hub.message = MagicMock()
    cb_hub.message.edit_text = AsyncMock()
    await cb_launder_hub(cb_hub)
    cb_hub.answer.assert_called_once()
    cb_hub.message.edit_text.assert_called_once()

    # 4. Test callback launder_do_half (launder 20,000 out of 40,000)
    cb_half = MagicMock()
    cb_half.from_user.id = user_id
    cb_half.data = "launder_do_half"
    cb_half.answer = AsyncMock()
    cb_half.message = MagicMock()
    cb_half.message.edit_text = AsyncMock()
    await cb_launder_do_half(cb_half)
    cb_half.answer.assert_called_once()
    cb_half.message.edit_text.assert_called_once()

    items_after_half = await get_user_active_items(db, user_id, board_id)
    assert items_after_half["dirty_balance"] == 20_000.0
    bal_after_half = await common.database.get_user_global_balance(db, user_id)
    assert bal_after_half == 14_000.0  # 70% of 20,000

    # 5. Test callback launder_do_all (launder remaining 20,000)
    cb_all = MagicMock()
    cb_all.from_user.id = user_id
    cb_all.data = "launder_do_all"
    cb_all.answer = AsyncMock()
    cb_all.message = MagicMock()
    cb_all.message.edit_text = AsyncMock()
    await cb_launder_do_all(cb_all)
    cb_all.answer.assert_called_once()
    cb_all.message.edit_text.assert_called_once()

    items_after_all = await get_user_active_items(db, user_id, board_id)
    assert items_after_all["dirty_balance"] == 0.0
    bal_after_all = await common.database.get_user_global_balance(db, user_id)
    assert bal_after_all == 28_000.0  # 14,000 + 14,000


@pytest.mark.asyncio
async def test_cmd_loan_interactive_menu_and_callbacks(isolated_test_db):
    """
    Tests interactive loan menu when /loan is called without arguments,
    and handles callbacks for presets (500, 1000, 2500, 5000) and paydebt.
    """
    db = isolated_test_db
    user_id = 7005
    board_id = "b"

    # 1. /loan without args -> shows rich menu card
    await save_user_active_items(db, user_id, {"credit_rating": 120, "loan_owed": 0}, board_id)
    msg = MagicMock()
    msg.from_user.id = user_id
    msg.text = "/loan"
    msg.reply = AsyncMock()
    await cmd_loan(msg)
    msg.reply.assert_called_once()
    card_text = msg.reply.call_args[0][0]
    kb = msg.reply.call_args[1]["reply_markup"]

    assert "БЫСТРОШЕКЕЛЬ ПАХОМА" in card_text
    assert "Кредитный рейтинг:</b> 120" in card_text
    assert "Условия кредитования:" in card_text
    assert len(kb.inline_keyboard) == 4
    # Check buttons
    assert kb.inline_keyboard[0][0].callback_data == "loan_take_500"
    assert kb.inline_keyboard[0][1].callback_data == "loan_take_1000"
    assert kb.inline_keyboard[1][0].callback_data == "loan_take_2500"
    assert kb.inline_keyboard[1][1].callback_data == "loan_take_5000"
    assert kb.inline_keyboard[2][0].callback_data == "loan_paydebt_full"
    assert kb.inline_keyboard[3][0].callback_data == "work_hub"

    # 2. Test callback loan_hub
    cb_hub = MagicMock()
    cb_hub.from_user.id = user_id
    cb_hub.data = "loan_hub"
    cb_hub.answer = AsyncMock()
    cb_hub.message = MagicMock()
    cb_hub.message.edit_text = AsyncMock()
    await cb_loan_hub(cb_hub)
    cb_hub.answer.assert_called_once()
    cb_hub.message.edit_text.assert_called_once()

    # 3. Borrow 2,500 ₪ via callback loan_take_2500
    cb_take = MagicMock()
    cb_take.from_user.id = user_id
    cb_take.data = "loan_take_2500"
    cb_take.answer = AsyncMock()
    cb_take.message = MagicMock()
    cb_take.message.edit_text = AsyncMock()
    await cb_loan_take_preset(cb_take)
    cb_take.answer.assert_called_once()
    cb_take.message.edit_text.assert_called_once()

    # User now has 2,500 balance and owes 3,000 (2500 * 1.20)
    bal = await common.database.get_user_global_balance(db, user_id)
    assert bal == 2500.0
    items = await get_user_active_items(db, user_id, board_id)
    assert items["loan_owed"] == 3000
    assert items["loan_amount"] == 2500

    # 4. Attempting to take another loan via callback is rejected
    cb_take2 = MagicMock()
    cb_take2.from_user.id = user_id
    cb_take2.data = "loan_take_500"
    cb_take2.answer = AsyncMock()
    cb_take2.message = MagicMock()
    cb_take2.message.edit_text = AsyncMock()
    await cb_loan_take_preset(cb_take2)
    cb_take2.answer.assert_called_with("Ошибка оформления займа!", show_alert=True)

    # 5. Repay via callback loan_paydebt_full
    # Add 1,000 to user balance so balance is 3,500 >= 3,000
    await common.database.add_user_global_balance(db, user_id, board_id, 1000.0)
    cb_pay = MagicMock()
    cb_pay.from_user.id = user_id
    cb_pay.data = "loan_paydebt_full"
    cb_pay.answer = AsyncMock()
    cb_pay.message = MagicMock()
    cb_pay.message.edit_text = AsyncMock()
    await cb_loan_paydebt_full(cb_pay)
    cb_pay.answer.assert_called_with("🤝 Долг полностью погашен!", show_alert=False)

    items_repaid = await get_user_active_items(db, user_id, board_id)
    assert items_repaid["loan_owed"] == 0
    assert items_repaid["credit_rating"] == 130  # Increased rating +10


def test_help_sections_multilingual_crime_darknet_loan_heist():
    """
    Verifies that comprehensive documentation for /help crime, /help darknet,
    /help loan, /help heist exists across all three languages: RU, EN, and JP.
    """
    required_sections = ["crime", "darknet", "loan", "heist"]
    languages = ["ru", "en", "jp"]

    for sec in required_sections:
        for lang in languages:
            text = get_help_hub_page(sec, lang=lang)
            assert isinstance(text, str)
            assert len(text) > 100, f"Section {sec} in {lang} is too short!"

            # Balanced HTML tags
            for tag in ["b", "i", "code", "a"]:
                open_c = text.count(f"<{tag}>") + text.count(f"<{tag} ")
                close_c = text.count(f"</{tag}>")
                assert open_c == close_c, f"Unbalanced tag {tag} in {sec} ({lang})"


def test_help_darknet_items_descriptions():
    """
    Verifies that /help darknet covers all required darknet items:
    lockpicks, fake ksiva, 5g jammer, master key, bribe envelope, chloroform.
    """
    for lang in ["ru", "en", "jp"]:
        text = get_help_hub_page("darknet", lang=lang)

        # Check item identifiers
        assert "lockpick" in text
        assert "fake_ksiva" in text
        assert "jammer" in text
        assert "master_key" in text
        assert "bribe_envelope" in text
        assert "chloroform" in text

        # Check prices & mechanics mentioned
        assert "400" in text      # lockpick base
        assert "250" in text      # fake ksiva base
        assert "1,200" in text or "1200" in text  # jammer base
        assert "5,000" in text or "5000" in text  # master key base
        assert "2,500" in text or "2500" in text  # bribe envelope base
        assert "1,500" in text or "1500" in text  # chloroform base


def test_help_hub_page_aliases():
    """
    Verifies that get_help_hub_page maps aliases like 'налет', 'займ', 'heists', 'loans'.
    """
    # Russian aliases
    assert get_help_hub_page("налет", lang="ru") == get_help_hub_page("heist", lang="ru")
    assert get_help_hub_page("займ", lang="ru") == get_help_hub_page("loan", lang="ru")
    assert get_help_hub_page("даркнет", lang="ru") == get_help_hub_page("darknet", lang="ru")
    assert get_help_hub_page("криминал", lang="ru") == get_help_hub_page("crime", lang="ru")

    # English plural aliases
    assert get_help_hub_page("heists", lang="en") == get_help_hub_page("heist", lang="en")
    assert get_help_hub_page("loans", lang="en") == get_help_hub_page("loan", lang="en")


@pytest.mark.asyncio
async def test_launder_hub_from_photo_message_navigation(isolated_test_db):
    """
    Verifies that opening /launder from a photo banner (such as Bank Hub)
    deletes the photo banner and sends clean text menu with buttons.
    """
    db = isolated_test_db
    user_id = 8801
    await save_user_active_items(db, user_id, {"dirty_balance": 50_000.0}, "b")

    from aiogram import types
    cb = MagicMock(spec=types.CallbackQuery)
    cb.from_user = MagicMock(spec=types.User, id=user_id)
    cb.data = "launder_hub"
    cb.answer = AsyncMock()
    msg = MagicMock(spec=types.Message)
    msg.photo = [MagicMock()]
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()
    cb.message = msg

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await cb_launder_hub(cb)

    msg.delete.assert_called_once()
    msg.answer.assert_called_once()
    sent_text = msg.answer.call_args[0][0] if msg.answer.call_args[0] else msg.answer.call_args[1].get('text', '')
    assert "ТЕНЕВАЯ ПРАЧЕЧНАЯ АБУ" in sent_text
    cb.answer.assert_called_once()


@pytest.mark.asyncio
async def test_loan_hub_and_preset_from_photo_message_navigation(isolated_test_db):
    """
    Verifies that opening /loan or borrowing from a photo banner (such as Work Hub)
    deletes the photo banner and sends clean text menu, without throwing TelegramBadRequest.
    """
    db = isolated_test_db
    user_id = 8802
    await save_user_active_items(db, user_id, {"credit_rating": 100, "loan_owed": 0}, "b")

    # 1. Open loan hub from photo banner
    from aiogram import types
    cb = MagicMock(spec=types.CallbackQuery)
    cb.from_user = MagicMock(spec=types.User, id=user_id)
    cb.data = "loan_hub"
    cb.answer = AsyncMock()
    msg = MagicMock(spec=types.Message)
    msg.photo = [MagicMock()]
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()
    cb.message = msg

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await cb_loan_hub(cb)

    msg.delete.assert_called_once()
    msg.answer.assert_called_once()
    sent_text = msg.answer.call_args[0][0] if msg.answer.call_args[0] else msg.answer.call_args[1].get('text', '')
    assert "БЫСТРОШЕКЕЛЬ ПАХОМА" in sent_text
    cb.answer.assert_called_once()

    # 2. Take loan preset from photo banner
    cb_take = MagicMock(spec=types.CallbackQuery)
    cb_take.from_user = MagicMock(spec=types.User, id=user_id)
    cb_take.data = "loan_take_500"
    cb_take.answer = AsyncMock()
    msg_take = MagicMock(spec=types.Message)
    msg_take.photo = [MagicMock()]
    msg_take.delete = AsyncMock()
    msg_take.answer = AsyncMock()
    cb_take.message = msg_take

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await cb_loan_take_preset(cb_take)

    msg_take.delete.assert_called_once()
    msg_take.answer.assert_called_once()
    cb_take.answer.assert_called_with("🪙 Займ 500 ₪ оформлен!", show_alert=False)


def test_combat_gear_skips_broken_expired_dict_and_no_double_count():
    """count_user_combat_gear handles corrupt/broken/expired dicts and deduplicates equipped keywords."""
    now_ts = time.time()
    # Equipped shit_gun + shit_gun inventory flag must count once, not twice
    assert count_user_combat_gear({"equipped_weapon": "shit_gun", "shit_gun": True}) == 1
    # Nested broken dict is excluded
    assert count_user_combat_gear({"equipped_head": "hat_helmet", "hat_helmet": {"broken": True}}) == 0
    # Flagged keyword broken is excluded
    assert count_user_combat_gear({"hat_helmet": True, "hat_helmet_broken": True}) == 0
    # Non-numeric durability string does not crash
    assert count_user_combat_gear({"equipped_torso": "body_armor", "body_armor_durability": "corrupt"}) == 1
    # Zero durability is excluded
    assert count_user_combat_gear({"equipped_torso": "body_armor", "body_armor_durability": 0}) == 0
    # Permanent flag overrides old expires
    assert count_user_combat_gear({
        "equipped_head": "hat_helmet",
        "hat_helmet_is_permanent": True,
        "hat_helmet_expires": now_ts - 100,
    }) == 1


@pytest.mark.asyncio
async def test_heist_solo_cancel_clears_cooldown_win_caps_stars_and_hub_board(isolated_test_db):
    """
    1. Solo-cancelled heist clears _user_last_heist_ts and falls back to send_message if edit fails.
    2. Winning heist caps wanted_stars at 5 and records wanted_updated_at.
    3. cb_heist_hub forwards board_id to cmd_start_heist.
    """
    from aiogram import types
    from heist_and_loan_engine import cb_heist_hub, _user_last_heist_ts

    db = isolated_test_db
    p1, p2 = 8901, 8902

    # 1. Solo cancel clears cooldown and uses send_message fallback when edit_message_text fails
    _user_last_heist_ts[p1] = time.time()
    solo_lobby = HeistLobby(
        lobby_id="heist_solo_cd_test",
        chat_id=-1008901,
        initiator_id=p1,
        initiator_name="Анон1",
        board_id="b",
    )
    solo_lobby.message_id = 401
    active_heist_lobbies[solo_lobby.lobby_id] = solo_lobby
    chat_active_heist[solo_lobby.chat_id] = solo_lobby.lobby_id

    mock_bot = AsyncMock()
    mock_bot.edit_message_text = AsyncMock(side_effect=RuntimeError("message deleted"))
    mock_bot.send_message = AsyncMock()

    res_cancel = await resolve_heist(solo_lobby.lobby_id, bot=mock_bot, db=db)
    assert res_cancel["status"] == "cancelled"
    assert p1 not in _user_last_heist_ts
    mock_bot.send_message.assert_awaited_once()

    # 2. Winning heist caps wanted_stars at 5 and sets wanted_updated_at
    await save_user_active_items(db, p1, {"wanted_stars": 4, "bounty_pool": 20000.0}, "b")
    await save_user_active_items(db, p2, {"wanted_stars": 1, "bounty_pool": 5000.0}, "b")
    win_lobby = HeistLobby(
        lobby_id="heist_win_cap_test",
        chat_id=-1008902,
        initiator_id=p1,
        initiator_name="Анон1",
        board_id="b",
    )
    win_lobby.participants = [p1, p2]
    win_lobby.participant_names = {p1: "Анон1", p2: "Анон2"}
    active_heist_lobbies[win_lobby.lobby_id] = win_lobby
    chat_active_heist[win_lobby.chat_id] = win_lobby.lobby_id

    res_win = await resolve_heist(win_lobby.lobby_id, bot=None, db=db, force_win=True, custom_loot_pool=500_000)
    assert res_win["status"] == "won"
    p1_items = await get_user_active_items(db, p1, "b")
    assert p1_items["wanted_stars"] == 5
    assert float(p1_items.get("wanted_updated_at", 0.0)) > 0.0

    # 3. cb_heist_hub forwards board_id to cmd_start_heist
    cb = MagicMock(spec=types.CallbackQuery)
    cb.from_user = MagicMock(spec=types.User, id=p1)
    cb.data = "heist_hub"
    cb.answer = AsyncMock()
    cb.bot = AsyncMock()
    cb.message = MagicMock(spec=types.Message)

    with patch("heist_and_loan_engine.cmd_start_heist", new=AsyncMock()) as mock_start:
        await cb_heist_hub(cb, board_id="po")
        mock_start.assert_awaited_once()
        assert mock_start.call_args.kwargs.get("board_id") == "po"


@pytest.mark.asyncio
async def test_heist_multiboard_sync_zero_bal_confiscation_double_clicks_and_no_uid_leak(isolated_test_db):
    """
    1. Multi-board load/save in heist/launder reads dirty/gear/wanted from sibling boards ('a')
       and writes updates to all non-corrupt sibling boards without touching corrupt rows.
    2. Losing heist after spending casino balance to 0 or fractional amount leaves >= 0 balance.
    3. Concurrent cb_heist_join / cb_heist_start clicks cannot duplicate crew or double-resolve.
    4. Public heist result masks raw user_id using anon tag when display name is missing.
    """
    from aiogram import types
    from common.anon_identity import get_anon_id
    from heist_and_loan_engine import build_heist_keyboard, _user_last_heist_ts

    db = isolated_test_db
    u1, u2, u3 = 8951, 8952, 8953

    for b_seed in ("a", "po"):
        await db.execute(
            "INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES (?, ?, ?)",
            (b_seed, b_seed, b_seed),
        )
    await db.commit()

    # Seed u1 on board 'a' with dirty cash, 3★, shit_gun, active loan; empty '{}' on 'b'; corrupt on 'po'
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'a', 5000.0, ?)",
        (u1, json.dumps({
            "dirty_balance": 20_000.0,
            "wanted_stars": 3,
            "bounty_pool": 15000.0,
            "equipped_weapon": "shit_gun",
            "loan_owed": 600,
            "has_active_loan": True,
        })),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0.0, '{}')",
        (u1,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'po', 0.0, '{bad json')",
        (u1,),
    )
    await save_user_active_items(db, u2, {"wanted_stars": 0}, "b")
    await common.database.add_user_global_balance(db, u2, "b", 1000.0)
    await db.commit()

    # Launder invoked on 'b' finds dirty_balance from 'a' and zeroes 'a' too, preserving 'po' corrupt JSON
    ok_l, _, meta_l = await process_money_laundering(db, u1, "all", board_id="b")
    assert ok_l is True
    assert meta_l["clean"] == 14000
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'a'", (u1,)) as c:
        a_dict = json.loads((await c.fetchone())[0])
        assert a_dict["dirty_balance"] == 0.0
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'po'", (u1,)) as c:
        assert (await c.fetchone())[0] == "{bad json"

    # Heist win on 'b' preserves u1's 'a' gear bonus, caps 3★+2★ -> 5★, and keeps loan_owed from 'a'
    win_lobby = HeistLobby("heist_mb_win", -100895, u1, "Cap", board_id="b")
    win_lobby.participants = [u1, u2]
    # Intentionally omit u2 name from participant_names to verify raw user_id fallback uses Anon tag
    win_lobby.participant_names = {u1: "Cap"}
    active_heist_lobbies[win_lobby.lobby_id] = win_lobby
    chat_active_heist[win_lobby.chat_id] = win_lobby.lobby_id

    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock()
    res_w = await resolve_heist(win_lobby.lobby_id, bot=mock_bot, db=db, force_win=True, custom_loot_pool=400_000)
    assert res_w["status"] == "won"
    assert res_w["win_chance"] == 0.50  # 45% base + 5% shit_gun on board 'a'
    u1_a = await get_user_active_items(db, u1, "a")
    assert u1_a["wanted_stars"] == 5
    assert u1_a["loan_owed"] == 600
    sent_win_text = mock_bot.send_message.call_args.args[1]
    assert str(u2) not in sent_win_text
    assert get_anon_id(u2) in sent_win_text

    # Participant spends all cash down to 0 before heist loss -> balance stays >= 0
    await common.database.deduct_user_global_balance(
        db, u1, "b", await common.database.get_user_global_balance(db, u1)
    )
    await common.database.deduct_user_global_balance(
        db, u2, "b", await common.database.get_user_global_balance(db, u2)
    )
    lose_lobby = HeistLobby("heist_zero_bal_lose", -100896, u1, "Cap", board_id="b")
    lose_lobby.participants = [u1, u2]
    lose_lobby.participant_names = {u1: "Cap"}
    active_heist_lobbies[lose_lobby.lobby_id] = lose_lobby
    chat_active_heist[lose_lobby.chat_id] = lose_lobby.lobby_id

    res_l = await resolve_heist(lose_lobby.lobby_id, bot=mock_bot, db=db, force_win=False)
    assert res_l["status"] == "lost"
    assert await common.database.get_user_global_balance(db, u1) == 0.0
    assert await common.database.get_user_global_balance(db, u2) == 0.0
    sent_lose_text = mock_bot.send_message.call_args.args[1]
    assert str(u2) not in sent_lose_text
    assert get_anon_id(u2) in sent_lose_text

    # Concurrent cb_heist_join and cb_heist_start cannot double-join or double-resolve
    race_lobby = HeistLobby("heist_race_join_start", -100897, u1, "Cap", board_id="b")
    active_heist_lobbies[race_lobby.lobby_id] = race_lobby
    chat_active_heist[race_lobby.chat_id] = race_lobby.lobby_id

    def _mk_cb(uid, data_str):
        c = MagicMock(spec=types.CallbackQuery)
        c.from_user = MagicMock(spec=types.User, id=uid, full_name=f"Fighter {uid}", first_name=f"F{uid}")
        c.data = data_str
        c.answer = AsyncMock()
        c.bot = AsyncMock()
        c.message = MagicMock(spec=types.Message)
        c.message.photo = None
        c.message.video = None
        c.message.caption = None
        c.message.edit_text = AsyncMock()
        return c

    # Muted loser (u2) is rejected from joining a new heist; unmuted u4 joins strictly once under race
    u4 = 8954
    j_muted = _mk_cb(u2, f"heist_join:{race_lobby.lobby_id}")
    await cb_heist_join(j_muted)
    assert u2 not in race_lobby.participants

    j_cb1 = _mk_cb(u4, f"heist_join:{race_lobby.lobby_id}")
    j_cb2 = _mk_cb(u4, f"heist_join:{race_lobby.lobby_id}")
    await asyncio.gather(cb_heist_join(j_cb1), cb_heist_join(j_cb2))
    assert race_lobby.participants.count(u4) == 1

    s_cb1 = _mk_cb(u1, f"heist_start:{race_lobby.lobby_id}")
    s_cb2 = _mk_cb(u1, f"heist_start:{race_lobby.lobby_id}")
    with patch("heist_and_loan_engine.resolve_heist", new=AsyncMock(return_value={"status": "won"})) as mock_res:
        await asyncio.gather(cb_heist_start(s_cb1), cb_heist_start(s_cb2))
        assert mock_res.await_count == 1
    active_heist_lobbies.pop(race_lobby.lobby_id, None)
    chat_active_heist.pop(race_lobby.chat_id, None)

    # cmd_start_heist cleans up lobby and cooldown if message.reply raises
    _user_last_heist_ts.pop(u3, None)
    fail_msg = MagicMock(spec=types.Message)
    fail_msg.from_user = MagicMock(spec=types.User, id=u3, full_name=None, first_name=None)
    fail_msg.chat = MagicMock(id=-100898)
    fail_msg.reply = AsyncMock(side_effect=RuntimeError("Telegram down"))
    fail_msg.bot = AsyncMock()
    with pytest.raises(RuntimeError):
        await cmd_start_heist(fail_msg, board_id="b")
    assert -100898 not in chat_active_heist
    assert u3 not in _user_last_heist_ts


@pytest.mark.asyncio
async def test_heist_cross_board_isolation_credit_rating_and_group_menu_owner(isolated_test_db):
    """
    Verifies B7 & B8 audit invariants:
    1. check_participant_isolated checks all boards in DB & shared_state RAM.
    2. _load_user_active_items_strict preserves penalized credit_rating < 100 against default 100 on other boards.
    3. save_user_active_items logs error & leaves non-dict sibling JSON intact.
    4. Group menu ownership blocks strangers on launder/loan buttons while allowing the menu owner.
    """
    import logging
    import common.database
    import shared_state
    from aiogram import types
    from common.bot_helpers import _MENU_MESSAGE_OWNERS
    from heist_and_loan_engine import (
        cb_launder_do_all,
        cb_launder_do_half,
        cb_launder_hub,
        cb_loan_hub,
        cb_loan_paydebt_full,
        cb_loan_take_preset,
        check_participant_isolated,
        cmd_loan,
        cmd_money_laundering,
        get_user_active_items,
        save_user_active_items,
    )

    db = isolated_test_db
    owner_id, stranger_id = 8961, 8962
    for b_seed in ("a", "po"):
        await db.execute(
            "INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES (?, ?, ?)",
            (b_seed, b_seed, b_seed),
        )
    await db.execute(
        "INSERT OR IGNORE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 100.0, ?, 0)",
        (owner_id, json.dumps({"dirty_balance": 2000.0, "credit_rating": 65})),
    )
    await db.execute(
        "INSERT OR IGNORE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'a', 0.0, ?, 1)",
        (owner_id, json.dumps({"credit_rating": 100})),
    )
    await db.execute(
        "INSERT OR IGNORE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'po', 0.0, '[1, 2, 3]', 0)",
        (owner_id,),
    )
    await db.commit()

    # 1. Cross-board DB isolation on 'a' blocks 'b'
    assert await check_participant_isolated(db, owner_id, "b") is True

    # 1b. Cross-board RAM isolation on 'a' blocks 'b' even when DB is_isolated=0
    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (owner_id,))
    await db.commit()
    shared_state.board_data.setdefault("a", {}).setdefault("user_settings", {})[owner_id] = {"is_isolated": True}
    try:
        assert await check_participant_isolated(db, owner_id, "b") is True
    finally:
        shared_state.board_data.get("a", {}).get("user_settings", {}).pop(owner_id, None)

    # 2. Penalized credit_rating < 100 is not erased by default 100 on sibling board 'a'
    merged_a = await get_user_active_items(db, owner_id, "a")
    assert merged_a.get("credit_rating") == 65

    # 3. Non-dict sibling JSON logs error and remains untouched
    with patch("heist_and_loan_engine.logger.error") as mock_err:
        ok_save = await save_user_active_items(db, owner_id, {"dirty_balance": 2000.0, "credit_rating": 65}, "b")
        assert ok_save is True
        assert mock_err.called
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'po'", (owner_id,)) as c:
        assert (await c.fetchone())[0] == "[1, 2, 3]"

    # 4. Group menu ownership blocks strangers across launder and loan callbacks
    group_chat_id = -1009911
    launder_msg_id, loan_msg_id = 5501, 5502

    def _mk_cmd_msg(uid, msg_id, txt):
        m = MagicMock(spec=types.Message)
        m.from_user = MagicMock(spec=types.User, id=uid)
        m.chat = MagicMock(id=group_chat_id, type="supergroup")
        m.text = txt
        sent_obj = MagicMock(chat=MagicMock(id=group_chat_id), message_id=msg_id)
        m.reply = AsyncMock(return_value=sent_obj)
        return m

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await cmd_money_laundering(_mk_cmd_msg(owner_id, launder_msg_id, "/launder"), board_id="b")
        await cmd_loan(_mk_cmd_msg(owner_id, loan_msg_id, "/loan"), board_id="b")

        def _mk_group_cb(uid, msg_id, data_str):
            c = MagicMock(spec=types.CallbackQuery)
            c.from_user = MagicMock(spec=types.User, id=uid)
            c.data = data_str
            c.answer = AsyncMock()
            c.bot = AsyncMock()
            c.message = MagicMock(spec=types.Message)
            c.message.chat = MagicMock(id=group_chat_id, type="supergroup")
            c.message.message_id = msg_id
            c.message.photo = None
            c.message.video = None
            c.message.caption = None
            c.message.edit_text = AsyncMock()
            return c

        try:
            for fn, mid, data_str in [
                (cb_launder_hub, launder_msg_id, "launder_hub"),
                (cb_launder_do_all, launder_msg_id, "launder_do_all"),
                (cb_launder_do_half, launder_msg_id, "launder_do_half"),
                (cb_loan_hub, loan_msg_id, "loan_hub"),
                (cb_loan_take_preset, loan_msg_id, "loan_take_500"),
                (cb_loan_paydebt_full, loan_msg_id, "loan_paydebt_full"),
            ]:
                stranger_cb = _mk_group_cb(stranger_id, mid, data_str)
                await fn(stranger_cb, board_id="b")
                stranger_cb.answer.assert_called_once()
                assert stranger_cb.answer.call_args.kwargs.get("show_alert") is True
                stranger_cb.message.edit_text.assert_not_called()

            # Owner can execute cb_launder_do_half & cb_loan_take_preset cleanly
            owner_half = _mk_group_cb(owner_id, launder_msg_id, "launder_do_half")
            await cb_launder_do_half(owner_half, board_id="b")
            owner_half.message.edit_text.assert_called_once()

            # Adjust balance <= 500 to allow loan_take_500 for owner
            bal_now = await common.database.get_user_global_balance(db, owner_id)
            if bal_now > 500:
                await common.database.deduct_user_global_balance(db, owner_id, "b", bal_now - 100.0)
            owner_loan = _mk_group_cb(owner_id, loan_msg_id, "loan_take_500")
            await cb_loan_take_preset(owner_loan, board_id="b")
            owner_loan.message.edit_text.assert_called_once()
        finally:
            _MENU_MESSAGE_OWNERS.pop((group_chat_id, launder_msg_id), None)
            _MENU_MESSAGE_OWNERS.pop((group_chat_id, loan_msg_id), None)


# =============================================================================
# SYSTEM 5: REGRESSION TESTS (DUST, IEEE-754, /LAUNDER 1, PREVIEW, NAN, ANON, BANK DEPOSITS)
# =============================================================================

@pytest.mark.asyncio
async def test_launder_dust_ieee754_one_shekel_preview_nan_and_allow_persist(isolated_test_db):
    from heist_and_loan_engine import _execute_laundering_core

    db = isolated_test_db
    board_id = "b"

    # 1. Sub-1 dust (0.28) auto-clears with honest message and creates NO 0.0 UserTransactions row
    u_dust = 97101
    await save_user_active_items(db, u_dust, {"dirty_balance": 0.28}, board_id)
    ok_d, msg_d, data_d = await process_money_laundering(db, u_dust, "all", board_id=board_id)
    assert ok_d is False
    assert data_d["dirty_balance"] == 0.0
    assert data_d["clean"] == 0
    assert data_d["fee"] == 0
    assert "0.28" in msg_d
    assert (await get_user_active_items(db, u_dust, board_id)).get("dirty_balance") == 0.0
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE user_id = ?", (u_dust,)) as c:
        assert (await c.fetchone())[0] == 0

    # 2. 100.28 with /launder all zeros remaining_dirty to exact 0.0 (no 0.2799999999999727)
    u_all = 97102
    await save_user_active_items(db, u_all, {"dirty_balance": 100.28}, board_id)
    ok_a, _, data_a = await process_money_laundering(db, u_all, "all", board_id=board_id)
    assert ok_a is True
    assert data_a["amount_laundered"] == 100
    assert data_a["fee"] == 30
    assert data_a["clean"] == 70
    assert data_a["remaining_dirty"] == 0.0
    assert (await get_user_active_items(db, u_all, board_id)).get("dirty_balance") == 0.0

    # 3. /launder 1 exploit closed: fee=1, clean=0, Abu Fund receives 1.0, user clean balance stays 0.0
    u_one = 97103
    await save_user_active_items(db, u_one, {"dirty_balance": 5.0}, board_id)
    abu_before = await common.database.get_abu_fund_total(db)
    ok_1, _, data_1 = await process_money_laundering(db, u_one, "1", board_id=board_id)
    assert ok_1 is True
    assert data_1["fee"] == 1
    assert data_1["clean"] == 0
    assert data_1["remaining_dirty"] == 4.0
    assert await common.database.get_abu_fund_total(db) == abu_before + 1.0
    assert await common.database.get_user_global_balance(db, u_one) == 0.0

    # 4. Preview rounding for 5 ₪: clean + tax == 5 (3 + 2 == 5, never 4 + 2 == 6)
    preview_5 = format_launder_menu_text(5.0)
    assert "чистыми <b>+3 ₪</b> (налог: 2 ₪)" in preview_5

    # 5. NaN / Inf dirty_balance safely treated as 0.0 without crashing
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        preview_bad = format_launder_menu_text(bad_val)
        assert "0 ₪" in preview_bad
        ok_bad, msg_bad, data_bad = await _execute_laundering_core(
            None, 97104, "all", board_id, {"dirty_balance": bad_val}, allow_persist=False
        )
        assert ok_bad is False
        assert data_bad["dirty_balance"] == 0.0
        assert "нет меченых шекелей" in msg_bad

    # 6. allow_persist=False with valid dirty_balance returns honest DB-confirmation error (not "no dirty shekels")
    ok_ap, msg_ap, data_ap = await _execute_laundering_core(
        db, 97105, "10", board_id, {"dirty_balance": 100.0}, allow_persist=False
    )
    assert ok_ap is False
    assert "нет меченых шекелей" not in msg_ap
    assert "базе данных" in msg_ap
    assert data_ap["dirty_balance"] == 100.0


@pytest.mark.asyncio
async def test_heist_uses_anon_label_not_real_telegram_name(isolated_test_db):
    from common.anon_identity import get_anon_id
    from heist_and_loan_engine import _user_last_heist_ts

    init_id, join_id = 97201, 97202
    _user_last_heist_ts.pop(init_id, None)
    chat_id = -10097201

    msg = MagicMock()
    msg.from_user = MagicMock(id=init_id, full_name="Real Secret Name", first_name="RealFirst")
    msg.chat = MagicMock(id=chat_id)
    msg.bot = MagicMock()
    sent_msg = MagicMock(message_id=701)
    msg.reply = AsyncMock(return_value=sent_msg)

    await cmd_start_heist(msg, board_id="b")
    lobby_id = chat_active_heist[chat_id]
    lobby = active_heist_lobbies[lobby_id]
    if lobby.timer_task:
        lobby.timer_task.cancel()

    assert "Real Secret Name" not in lobby.initiator_name
    assert "RealFirst" not in lobby.initiator_name
    assert get_anon_id(init_id) in lobby.initiator_name
    sent_text = msg.reply.call_args[0][0]
    assert "Real Secret Name" not in sent_text
    assert get_anon_id(init_id) in sent_text

    cb = MagicMock()
    cb.data = f"heist_join:{lobby_id}"
    cb.from_user = MagicMock(id=join_id, full_name="Joiner Real Name", first_name="JoinerFirst")
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.photo = None
    cb.message.video = None
    cb.message.caption = None
    cb.message.edit_text = AsyncMock()

    await cb_heist_join(cb)
    assert "Joiner Real Name" not in lobby.participant_names[join_id]
    assert "JoinerFirst" not in lobby.participant_names[join_id]
    assert get_anon_id(join_id) in lobby.participant_names[join_id]
    edited_text = cb.message.edit_text.call_args.kwargs.get("text") or (
        cb.message.edit_text.call_args.args[0] if cb.message.edit_text.call_args.args else ""
    )
    assert "Joiner Real Name" not in edited_text
    assert get_anon_id(join_id) in edited_text


@pytest.mark.asyncio
async def test_loan_rejects_user_with_active_bank_deposit(isolated_test_db):
    db = isolated_test_db
    uid = 97301
    now = time.time()
    # Wallet is 0 ₪, but user hides 1,000 ₪ in BankDeposits
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0.0, '{}')",
        (uid,),
    )
    await db.execute(
        """
        INSERT INTO BankDeposits (
            user_id, board_id, tier_id, principal, daily_rate,
            created_at, locked_until, last_accrual_at, accrued_interest, status
        ) VALUES (?, 'b', 'sych', 1000.0, 0.005, ?, ?, ?, 25.0, 'active')
        """,
        (uid, now, now, now),
    )
    await db.commit()

    ok, msg, meta = await process_borrow_loan(db, uid, 1000, board_id="b")
    assert ok is False
    assert meta["error"] == "balance_too_high"
    assert meta["bank_balance"] == 1025.0
    assert "вкладах" in msg
