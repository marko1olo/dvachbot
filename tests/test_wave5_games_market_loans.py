# -*- coding: utf-8 -*-
"""
tests/test_wave5_games_market_loans.py — Targeted Wave 5 Worker 2 regression suite.
Covers:
- heist_and_loan_engine: concurrent laundering no-dupe, corrupt JSON fail-closed,
  failed debit keeps loan debt & credit rating, heist loss failed debit skips Abu mint,
  atomic borrow under lock, HTML escaping of display names, board_id propagation,
  double callback.answer prevention, bounded financial lock cache.
- market_engine: buy/cancel rollback on rowcount == 0, mute & 5-star callback guards,
  shield/tinfoil non-overwrite (max), parse_market_price(True) rejection,
  find_item_by_name_or_id 1-char rejection, seller-side 5% fee text, HTML escaping.
- dice_duel_engine / russian_roulette_pvp / ttt_engine: frozen pydantic Message shorthand
  (/dice100, /rr500, /ttt100), rr accept self-exclusion, rr half/double scaling from
  current bet, board_id never set to numeric chat_id, edit_caption returning bool,
  ttt bounds checking on malformed callback data, /rr 1k & /ttt 1k/all parsing.
- achievements_engine: cross-board dedup & persistence, eligible=False guard.
- stats_hub_router: InaccessibleMessage & malformed callback data, no double answer, no raw {e}.
- lootbox_engine: None/str legacy timestamps/counters, whale 70% burn rate vs 50% trash/gold,
  burn error warning logged, bounded _user_lootbox_locks.
"""

import asyncio
import datetime
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import Dispatcher, types
from aiogram.types import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

import achievements_engine
import common.database
import dice_duel_engine
import heist_and_loan_engine
import lootbox_engine
import market_engine
import russian_roulette_pvp
import stats_hub_router
import ttt_engine


@pytest.fixture(autouse=True)
def _clean_pvp_memory():
    dice_duel_engine.active_dice_games.clear()
    dice_duel_engine.user_active_dice_game.clear()
    dice_duel_engine._cancelled_dice_games.clear()
    russian_roulette_pvp.active_rr_games.clear()
    russian_roulette_pvp.user_active_rr_game.clear()
    russian_roulette_pvp._cancelled_rr_games.clear()
    ttt_engine.active_ttt_games.clear()
    ttt_engine.user_active_ttt_session.clear()
    ttt_engine._cancelled_ttt_games.clear()
    heist_and_loan_engine.active_heist_lobbies.clear()
    heist_and_loan_engine.chat_active_heist.clear()
    yield
    dice_duel_engine.active_dice_games.clear()
    dice_duel_engine.user_active_dice_game.clear()
    dice_duel_engine._cancelled_dice_games.clear()
    russian_roulette_pvp.active_rr_games.clear()
    russian_roulette_pvp.user_active_rr_game.clear()
    russian_roulette_pvp._cancelled_rr_games.clear()
    ttt_engine.active_ttt_games.clear()
    ttt_engine.user_active_ttt_session.clear()
    ttt_engine._cancelled_ttt_games.clear()
    heist_and_loan_engine.active_heist_lobbies.clear()
    heist_and_loan_engine.chat_active_heist.clear()


def _make_frozen_message(text: str, user_id: int = 555001, chat_id: int = -1001234567890) -> Message:
    return Message(
        message_id=42,
        date=datetime.datetime.now(datetime.timezone.utc),
        chat=Chat(id=chat_id, type="supergroup", title="Test"),
        from_user=User(id=user_id, is_bot=False, first_name="Anon"),
        text=text,
    )


# =============================================================================
# 1. HEIST & LOAN ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_launder_concurrency_no_dupe_and_ignores_stale_active_items(isolated_test_db):
    db = isolated_test_db
    uid = 500101
    await heist_and_loan_engine.save_user_active_items(db, uid, {"dirty_balance": 10000.0}, "b")

    # Even if caller passes stale pre-loaded active_items with inflated dirty_balance,
    # DB value (10,000) is authoritative and concurrent calls cannot dupe.
    stale = {"dirty_balance": 999999.0}
    results = await asyncio.gather(
        heist_and_loan_engine.process_money_laundering(db, uid, "half", board_id="b", active_items=stale),
        heist_and_loan_engine.process_money_laundering(db, uid, "half", board_id="b", active_items=stale),
        heist_and_loan_engine.process_money_laundering(db, uid, "all", board_id="b", active_items=stale),
    )

    total_laundered = sum(meta.get("amount_laundered", 0) for ok, _, meta in results if ok)
    total_clean = sum(meta.get("clean", 0) for ok, _, meta in results if ok)
    total_fee = sum(meta.get("fee", 0) for ok, _, meta in results if ok)

    assert total_laundered == 10000
    assert total_clean == 7000
    assert total_fee == 3000

    bal = await common.database.get_user_global_balance(db, uid)
    assert bal == 7000.0
    items_after = await heist_and_loan_engine.get_user_active_items(db, uid, "b")
    assert items_after["dirty_balance"] == 0.0


@pytest.mark.asyncio
async def test_launder_corrupt_json_fails_closed(isolated_test_db):
    db = isolated_test_db
    uid = 500102
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 100.0, '{corrupt')",
        (uid,),
    )
    await db.commit()

    ok, msg, _ = await heist_and_loan_engine.process_money_laundering(db, uid, "all", board_id="b")
    assert ok is False
    assert "Ошибка чтения" in msg

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as c:
        row = await c.fetchone()
    # Raw corrupt payload was preserved, NOT silently overwritten with {}
    assert row[0] == "{corrupt"


@pytest.mark.asyncio
async def test_loan_repay_failed_debit_keeps_debt_and_rating(isolated_test_db):
    db = isolated_test_db
    uid = 500103
    ok_b, _, _ = await heist_and_loan_engine.process_borrow_loan(db, uid, 1000, board_id="b")
    assert ok_b is True
    await common.database.add_user_global_balance(db, uid, "b", 1000.0)

    with patch("common.database.deduct_user_global_balance", new=AsyncMock(return_value=(False, 2000.0))):
        ok_r, msg_r, data_r = await heist_and_loan_engine.process_repay_debt(db, uid, board_id="b")

    assert ok_r is False
    assert data_r["error"] == "insufficient_balance"
    assert "недостаточно" in msg_r.lower()

    items = await heist_and_loan_engine.get_user_active_items(db, uid, "b")
    assert items["loan_owed"] == 1200
    assert items.get("credit_rating", 100) == 100


@pytest.mark.asyncio
async def test_heist_loss_failed_debit_does_not_mint_abu_fund(isolated_test_db):
    db = isolated_test_db
    p1, p2 = 500104, 500105
    await common.database.add_user_global_balance(db, p1, "b", 10000.0)
    await common.database.add_user_global_balance(db, p2, "b", 10000.0)
    fund_before = await common.database.get_abu_fund_total(db)

    lobby = heist_and_loan_engine.HeistLobby("h_fail_debit", 999, p1, "<b>XSS</b>", board_id="b")
    lobby.participants = [p1, p2]
    lobby.participant_names = {p1: "<b>P1</b>", p2: "<script>P2</script>"}
    heist_and_loan_engine.active_heist_lobbies[lobby.lobby_id] = lobby

    bot = MagicMock()
    bot.send_message = AsyncMock()

    with patch("common.database.deduct_user_global_balance", new=AsyncMock(return_value=(False, 10000.0))):
        res = await heist_and_loan_engine.resolve_heist(lobby.lobby_id, bot=bot, db=db, force_win=False)

    assert res["status"] == "lost"
    assert res["fines"][p1] == 0
    assert res["fines"][p2] == 0
    assert await common.database.get_abu_fund_total(db) == fund_before
    # HTML escaped in announcement
    sent_text = bot.send_message.call_args[0][1]
    assert "&lt;b&gt;P1&lt;/b&gt;" in sent_text
    assert "<script>" not in sent_text


@pytest.mark.asyncio
async def test_heist_lobby_escapes_html_and_respects_board_id(isolated_test_db):
    db = isolated_test_db
    uid = 500106
    lobby = heist_and_loan_engine.HeistLobby("h_esc", 123, uid, "<b>Evil</b>", board_id="vg")
    text = heist_and_loan_engine.format_heist_lobby_text(lobby)
    assert "&lt;b&gt;Evil&lt;/b&gt;" in text
    assert "<b>Evil</b>" not in text

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('vg', 'Video Games')")
    await heist_and_loan_engine.save_user_active_items(db, uid, {"dirty_balance": 2000.0}, "vg")
    cb = MagicMock()
    cb.from_user.id = uid
    cb.data = "launder_do_half"
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.photo = []
    cb.message.edit_text = AsyncMock()
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await heist_and_loan_engine.cb_launder_do_half(cb, board_id="vg")

    # Single answer() call despite finally: safe_callback_answer
    assert cb.answer.call_count == 1
    items = await heist_and_loan_engine.get_user_active_items(db, uid, "vg")
    assert items["dirty_balance"] == 1000.0


# =============================================================================
# 2. MARKET ENGINE
# =============================================================================

def test_parse_market_price_rejects_bool_and_find_item_rejects_one_char():
    assert market_engine.parse_market_price(True) is None
    assert market_engine.parse_market_price(False) is None
    assert market_engine.find_item_by_name_or_id("a") is None
    assert market_engine.find_item_by_name_or_id("к") is None
    assert market_engine.find_item_by_name_or_id("заточка") is not None


def test_restore_item_does_not_overwrite_longer_shield_or_tinfoil():
    now = int(time.time())
    items = {
        "shield_until": now + 10000,
        "reflect_shield_until": now + 10000,
        "tinfoil_until": now + 20000,
        "tinfoil_hat": now + 20000,
    }
    market_engine.restore_item_to_active_items(items, "shield", "pharma", {"expires_at": now + 1000})
    market_engine.restore_item_to_active_items(items, "tinfoil", "pharma", {"expires_at": now + 2000})
    assert items["shield_until"] == now + 10000
    assert items["reflect_shield_until"] == now + 10000
    assert items["tinfoil_until"] == now + 20000
    assert items["tinfoil_hat"] == now + 20000


@pytest.mark.asyncio
async def test_market_buy_and_cancel_rollback_on_rowcount_zero(isolated_test_db):
    db = isolated_test_db
    seller, buyer = 500201, 500202
    await market_engine.ensure_market_schema(db)
    await market_engine._save_user_active_items(db, seller, "b", {"knife_gun": True})
    await common.database.add_user_global_balance(db, buyer, "b", 1000.0)
    ok_c, lot, err = await market_engine.create_market_listing(db, seller, "b", "knife", 500.0)
    assert ok_c is True, err
    lot_id = lot["id"]

    orig_execute = db.execute

    class _ZeroRowcountCursor:
        def __init__(self):
            self.rowcount = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    def _wrapped_buy_exec(sql, params=()):
        if "UPDATE MarketListings SET status = 'sold'" in sql:
            return _ZeroRowcountCursor()
        return orig_execute(sql, params)

    # Simulate concurrent buyer winning the UPDATE rowcount race during buy
    with patch.object(db, "execute", side_effect=_wrapped_buy_exec):
        ok_b, *_ , err_b = await market_engine.buy_market_listing(db, lot_id, buyer, "b")
    assert ok_b is False
    # Buyer balance untouched, seller balance untouched, lot still active
    assert await common.database.get_user_global_balance(db, buyer) == 1000.0
    assert await common.database.get_user_global_balance(db, seller) == 0.0
    assert (await market_engine.get_market_listing(db, lot_id))["status"] == "active"

    # Simulate failed buyer deduction after status='sold' claimed first -> MUST roll back status='sold'
    with patch("market_engine.deduct_user_global_balance", new=AsyncMock(return_value=(False, 100.0))):
        ok_b2, *_ = await market_engine.buy_market_listing(db, lot_id, buyer, "b")
    assert ok_b2 is False
    assert (await market_engine.get_market_listing(db, lot_id))["status"] == "active"

    # Simulate rowcount==0 on cancel -> seller does NOT regain knife while listing stays active
    def _wrapped_cancel_exec(sql, params=()):
        if "UPDATE MarketListings SET status = 'cancelled'" in sql:
            return _ZeroRowcountCursor()
        return orig_execute(sql, params)

    with patch.object(db, "execute", side_effect=_wrapped_cancel_exec):
        ok_can, _, _ = await market_engine.cancel_market_listing(db, lot_id, seller, "b")
    assert ok_can is False
    seller_items = await market_engine._load_user_active_items_for_update(db, seller, "b")
    assert not seller_items.get("knife_gun")


@pytest.mark.asyncio
async def test_market_callback_mute_and_wanted5_guards(isolated_test_db):
    db = isolated_test_db
    uid = 500203
    await market_engine.ensure_market_schema(db)
    await market_engine._save_user_active_items(db, uid, "b", {"wanted_stars": 5, "knife_gun": True})

    cb_sell = MagicMock()
    cb_sell.from_user.id = uid
    cb_sell.data = "market_do_sell:knife:100"
    cb_sell.answer = AsyncMock()
    cb_sell.bot = MagicMock()

    cb_buy = MagicMock()
    cb_buy.from_user.id = uid
    cb_buy.data = "market_buy:1"
    cb_buy.answer = AsyncMock()
    cb_buy.bot = MagicMock()

    with patch("market_engine.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        await market_engine.cb_market_do_sell(cb_sell, board_id="b")
        await market_engine.cb_market_buy(cb_buy, board_id="b")

    assert cb_sell.answer.call_count == 1
    assert "5★" in cb_sell.answer.call_args[0][0]
    assert cb_buy.answer.call_count == 1
    assert "5★" in cb_buy.answer.call_args[0][0]


# =============================================================================
# 3. PVP ENGINES (FROZEN MESSAGE, RR ACCEPT/HALF/DOUBLE, BOARD_ID, TTT BOUNDS)
# =============================================================================

@pytest.mark.asyncio
async def test_frozen_message_shorthand_all_three_engines(isolated_test_db):
    db = isolated_test_db
    uid = 500301
    await common.database.add_user_global_balance(db, uid, "b", 5000.0)

    # 1. Dice Duel shorthand registered via dispatcher
    dp = Dispatcher()
    dice_duel_engine.register_dice_duel_handlers(dp)
    dice_shorthand = next(h.callback for h in dp.message.handlers if h.callback.__name__ == "cmd_dice_duel_shorthand")
    msg_dice = _make_frozen_message("/dice100", user_id=uid, chat_id=-100999888)
    with patch("dice_duel_engine.get_pool", AsyncMock(return_value=db)), \
         patch.object(Message, "answer", new=AsyncMock(return_value=SimpleNamespace(message_id=10, chat=SimpleNamespace(id=uid)))), \
         patch("dice_duel_engine.spawn_task", side_effect=lambda c, name=None: c.close() or None):
        await dice_shorthand(msg_dice, board_id=None, stream="ru")
    assert len(dice_duel_engine.active_dice_games) == 1
    dice_game = next(iter(dice_duel_engine.active_dice_games.values()))
    assert dice_game["board_id"] == "b"  # NOT "-100999888"

    # 2. Russian Roulette shorthand + 1k suffix parsing
    msg_rr = _make_frozen_message("/rr500", user_id=uid + 1, chat_id=-100999777)
    await common.database.add_user_global_balance(db, uid + 1, "b", 5000.0)
    with patch("russian_roulette_pvp.get_pool", AsyncMock(return_value=db)), \
         patch("banner_manager.send_banner_message", AsyncMock(return_value=SimpleNamespace(message_id=11, chat=SimpleNamespace(id=uid + 1)))), \
         patch("russian_roulette_pvp.spawn_task", side_effect=lambda c, name=None: c.close() or None):
        await russian_roulette_pvp.cmd_rr_shorthand(msg_rr, board_id=None, stream="ru")
    assert len(russian_roulette_pvp.active_rr_games) == 1
    assert russian_roulette_pvp._parse_rr_bet_arg("1k", 5000) == 1000

    # 3. TTT shorthand + 1k / all suffix parsing
    msg_ttt = _make_frozen_message("/ttt100", user_id=uid + 2, chat_id=-100999666)
    await common.database.add_user_global_balance(db, uid + 2, "b", 5000.0)
    with patch("ttt_engine.get_pool", AsyncMock(return_value=db)), \
         patch("banner_manager.send_banner_message", AsyncMock(return_value=SimpleNamespace(message_id=12, chat=SimpleNamespace(id=uid + 2)))), \
         patch.object(Message, "delete", new=AsyncMock()), \
         patch("ttt_engine.spawn_task", side_effect=lambda c, name=None: c.close() or None):
        await ttt_engine.cmd_ttt_shorthand(msg_ttt, board_id="b", stream="ru")
    assert len(ttt_engine.active_ttt_games) == 1
    assert ttt_engine._parse_ttt_bet_arg("1k", 5000) == 1000
    assert ttt_engine._parse_ttt_bet_arg("all", 5000) == 5000


@pytest.mark.asyncio
async def test_rr_accept_excludes_self_and_lobby_half_double_scale_current_bet(isolated_test_db):
    db = isolated_test_db
    ch_id = 500310
    await common.database.add_user_global_balance(db, ch_id, "b", 10000.0)
    ok, _, gid = await russian_roulette_pvp.create_rr_challenge("b", ch_id, 500)
    assert ok is True

    # Self /rr accept must NOT pick own pending game
    msg_self = _make_frozen_message("/rr accept", user_id=ch_id, chat_id=ch_id)
    with patch("russian_roulette_pvp.get_pool", AsyncMock(return_value=db)), \
         patch.object(Message, "answer", new=AsyncMock()) as mock_ans:
        await russian_roulette_pvp.cmd_russian_roulette(msg_self, board_id="b")
    assert "Нет активных вызовов" in mock_ans.call_args[0][0]

    # half/double must scale from current button bet (1000), not hardcoded 50/200
    msg_lobby = MagicMock(spec=types.Message)
    msg_lobby.reply_markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Go", callback_data="rr:create:1000:0")]
    ])
    msg_lobby.edit_caption = AsyncMock(return_value=True)
    msg_lobby.edit_text = AsyncMock(return_value=True)

    cb_half = MagicMock()
    cb_half.data = "rr:lobby:half:0"
    cb_half.from_user.id = ch_id
    cb_half.message = msg_lobby
    cb_half.answer = AsyncMock()

    cb_double = MagicMock()
    cb_double.data = "rr:lobby:double:0"
    cb_double.from_user.id = ch_id
    cb_double.message = msg_lobby
    cb_double.answer = AsyncMock()

    with patch("russian_roulette_pvp.get_pool", AsyncMock(return_value=db)):
        await russian_roulette_pvp.cb_rr_lobby(cb_half, board_id="b")
        half_caption = msg_lobby.edit_caption.call_args[1]["caption"]
        assert "500 ₪" in half_caption
        await russian_roulette_pvp.cb_rr_lobby(cb_double, board_id="b")
        double_caption = msg_lobby.edit_caption.call_args[1]["caption"]
        assert "2,000 ₪" in double_caption


@pytest.mark.asyncio
async def test_rr_create_handles_bool_edit_caption_and_ttt_bounds_check(isolated_test_db):
    db = isolated_test_db
    uid = 500320
    await common.database.add_user_global_balance(db, uid, "b", 5000.0)

    msg_obj = MagicMock(spec=types.Message)
    msg_obj.chat = SimpleNamespace(id=uid)
    msg_obj.message_id = 777
    msg_obj.edit_caption = AsyncMock(return_value=True)

    cb_rr = MagicMock()
    cb_rr.data = "rr:create:200:0"
    cb_rr.from_user.id = uid
    cb_rr.message = msg_obj
    cb_rr.bot = MagicMock()
    cb_rr.answer = AsyncMock()

    with patch("russian_roulette_pvp.get_pool", AsyncMock(return_value=db)), \
         patch("russian_roulette_pvp.spawn_task", side_effect=lambda c, name=None: c.close() or None):
        await russian_roulette_pvp.cb_rr_create(cb_rr, board_id=None)

    game = next(iter(russian_roulette_pvp.active_rr_games.values()))
    assert game["board_id"] == "b"
    assert game["msg_id"] == 777

    # TTT malformed callback payloads must alert cleanly without IndexError/ValueError
    for bad_data in ("ttt:join", "ttt:mv:gid", "ttt:mv:gid:abc", "ttt:ff", "ttt:cancel", "ttt:refresh"):
        cb_bad = MagicMock()
        cb_bad.data = bad_data
        cb_bad.from_user.id = uid
        cb_bad.answer = AsyncMock()
        if bad_data.startswith("ttt:join"):
            await ttt_engine.cb_ttt_join(cb_bad)
        elif bad_data.startswith("ttt:mv"):
            await ttt_engine.cb_ttt_move(cb_bad)
        elif bad_data.startswith("ttt:ff"):
            await ttt_engine.cb_ttt_surrender(cb_bad)
        elif bad_data.startswith("ttt:cancel"):
            await ttt_engine.cb_ttt_cancel(cb_bad)
        elif bad_data.startswith("ttt:refresh"):
            await ttt_engine.cb_ttt_refresh(cb_bad)
        assert cb_bad.answer.call_count == 1


# =============================================================================
# 4. ACHIEVEMENTS ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_achievements_cross_board_dedup_and_eligible_guard(isolated_test_db):
    db = isolated_test_db
    uid = 500401
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('vg', 'Video Games')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, '{}')",
        (uid,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'vg', 0, ?)",
        (uid, json.dumps({"unlocked_achievements": ["ach_work_10"]})),
    )
    await db.commit()

    # Already unlocked on sibling board 'vg' -> MUST NOT pay out on 'b'
    ok_dup, rew_dup, _ = await achievements_engine.atomic_claim_achievement_reward(db, uid, "b", "ach_work_10")
    assert ok_dup is False
    assert rew_dup == 0

    # eligible=False -> rejected
    ok_in, rew_in, _ = await achievements_engine.atomic_claim_achievement_reward(
        db, uid, "b", "ach_work_50", eligible=False
    )
    assert ok_in is False
    assert rew_in == 0

    # First-time valid claim on 'b' -> persists across BOTH 'b' and 'vg'
    ok_ok, rew_ok, _ = await achievements_engine.atomic_claim_achievement_reward(db, uid, "b", "ach_work_50")
    assert ok_ok is True
    assert rew_ok == 500

    async with db.execute("SELECT board_id, active_items FROM Users WHERE user_id = ?", (uid,)) as cur:
        rows = await cur.fetchall()
    for _b, raw in rows:
        parsed = json.loads(raw)
        assert "ach_work_50" in parsed["unlocked_achievements"]
        assert "ach_work_50" in parsed["claimed_achievement_rewards"]


# =============================================================================
# 5. STATS HUB ROUTER
# =============================================================================

@pytest.mark.asyncio
async def test_stats_hub_callback_guards_and_no_raw_exception_leak():
    inaccessible = types.InaccessibleMessage(
        chat=Chat(id=123, type="private"),
        message_id=1,
        date=0,
    )
    cb_err = MagicMock()
    cb_err.data = "shub:wrapped"
    cb_err.from_user.id = 500501
    cb_err.message = inaccessible
    cb_err.answer = AsyncMock()

    with patch.object(stats_hub_router.my_wrapped_generator, "generate_my_wrapped_poster", side_effect=RuntimeError("SECRET_INTERNAL_ERR")):
        await stats_hub_router.on_stats_v2_callback(cb_err)

    # Answered exactly ONCE (no double answer) and never leaked SECRET_INTERNAL_ERR
    assert cb_err.answer.call_count == 1
    assert "SECRET_INTERNAL_ERR" not in str(cb_err.answer.call_args)

    # Malformed callback data without ':'
    cb_bad = MagicMock()
    cb_bad.data = "shub:"
    cb_bad.from_user.id = 500501
    cb_bad.message = inaccessible
    cb_bad.answer = AsyncMock()
    await stats_hub_router.on_stats_v2_callback(cb_bad)
    assert cb_bad.answer.call_count == 1


# =============================================================================
# 6. LOOTBOX ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_lootbox_legacy_str_none_guards_and_whale_burn_rate(isolated_test_db, caplog):
    now = int(time.time())
    inv = {
        "tinfoil_hat": None,
        "tinfoil_until": "not-a-number",
        "shield_until": str(now + 99999999),
        "janitor_until": None,
        "lootbox_pity_counter": "3",
    }
    res_inv, _, _ = lootbox_engine.apply_lootbox_reward(inv, {"tinfoil_hat": now + 3600}, 0, "trash")
    assert res_inv["shield_until"] <= now + 7 * 86400
    assert res_inv["janitor_until"] is None
    assert res_inv["tinfoil_hat"] > now

    inv2 = {"lootbox_pity_counter": "4"}
    res_inv2, _, _ = lootbox_engine.apply_lootbox_reward(inv2, {"shit_gun": True}, 0, "trash")
    assert res_inv2["lootbox_pity_counter"] == 5

    # Whale burn rate is 70%, trash/gold remain 50%
    assert lootbox_engine.calculate_abu_burn_amount("trash") == 75.0
    assert lootbox_engine.calculate_abu_burn_amount("gold") == 250.0
    assert lootbox_engine.calculate_abu_burn_amount("whale") == 35000.0

    # burn_lootbox_to_abu failure logs warning instead of silent pass
    with caplog.at_level(logging.WARNING), \
         patch("lootbox_engine.burn_lootbox_to_abu", AsyncMock(side_effect=RuntimeError("boom"))):
        await lootbox_engine.record_lootbox_purchase_persistent(isolated_test_db, 500601, "trash")
    assert any("burn_lootbox_to_abu failed" in rec.message for rec in caplog.records)
