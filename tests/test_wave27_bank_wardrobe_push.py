# -*- coding: utf-8 -*-
"""
tests/test_wave27_bank_wardrobe_push.py — Wave 27 regression tests for:
- event_push_engine (votemute default 3, pluralization, isolation filter, raid copy, HTML escaping, labels)
- bank_engine (hub navigation, tax holiday honesty, unlock-before-confirm, OBЭП single withdraw copy,
               locked warn owner tracking, wanted decay on deposit, safe HTML error, skuf reason typo)
- wardrobe_engine (skip expired gear during combat/work wear, broken equip warning, expired repair warning)
- lootbox_engine (preserve permanent gear on timed/tinfoil drop, <24h label, debounce pruning,
                  1-tap post-drop action keyboard, optional pity counter in result card)
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import auction_engine
import bank_engine
import event_push_engine
import lootbox_engine
import votemute_engine
import wardrobe_engine
from common.bot_helpers import get_menu_owner


def _all_cbs(kb: InlineKeyboardMarkup) -> list[str]:
    return [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]


def _all_texts(kb: InlineKeyboardMarkup) -> list[str]:
    return [b.text for row in kb.inline_keyboard for b in row if b.text]


# =============================================================================
# 1. event_push_engine
# =============================================================================

@pytest.mark.asyncio
async def test_push_votemute_open_default_matches_engine_and_pluralizes():
    import inspect

    sig = inspect.signature(event_push_engine.push_votemute_open)
    assert sig.parameters["votes_req"].default == votemute_engine.VOTES_REQUIRED == 3

    assert event_push_engine._plural_votes(1) == "голос"
    assert event_push_engine._plural_votes(3) == "голоса"
    assert event_push_engine._plural_votes(5) == "голосов"
    assert event_push_engine._plural_votes(11) == "голосов"

    with patch("event_push_engine.push_event_to_board", new_callable=AsyncMock, return_value=1) as mock_push:
        await event_push_engine.push_votemute_open(
            bot=MagicMock(),
            board_id="b",
            post_num=424242,
            target_anon_id="SecretAnon",
        )
    body = "\n".join(mock_push.call_args.kwargs["body_lines"])
    assert "3/3" not in body
    assert "1/3" in body
    assert "требуется 3 голоса" in body
    assert "SecretAnon" not in body


@pytest.mark.asyncio
async def test_event_push_excludes_isolated_users_across_boards(isolated_test_db):
    db = isolated_test_db
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', '/b/')")
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('a', '/a/')")
    now = time.time()

    normal_uid = 27001
    iso_uid = 27002
    blocked_uid = 27003

    await db.execute("INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'active', 0)", (normal_uid,))
    # Isolated on another board ('a'), active on 'b' -> MUST still be excluded!
    await db.execute("INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'active', 0)", (iso_uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'a', 'active', 1)", (iso_uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'blocked', 0)", (blocked_uid,))

    for uid in (normal_uid, iso_uid, blocked_uid):
        for i in range(6):
            await db.execute(
                "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', ?, '{}', ?, 0)",
                (uid, now - 120 - i * 10),
            )
    await db.commit()

    prioritized = await event_push_engine._prioritize_active_recipients([normal_uid, iso_uid, blocked_uid], "b", db=db)
    assert prioritized == [normal_uid]

    recent = await event_push_engine._filter_recent_board_posters([normal_uid, iso_uid, blocked_uid], "b", db=db)
    assert recent == [normal_uid]


@pytest.mark.asyncio
async def test_push_raid_oligarch_matches_auction_thresholds_and_escapes_html():
    assert auction_engine.RAID_PROLETARIAN_MAX_WEALTH == 25_000.0
    assert auction_engine.RAID_SMALL_BOARD_CREW == 3
    assert auction_engine.RAID_DEFAULT_CREW == 5

    with patch("event_push_engine.push_event_to_board", new_callable=AsyncMock, return_value=1) as mock_push:
        await event_push_engine.push_raid_oligarch(
            bot=MagicMock(),
            board_id="b",
            oligarch_anon_id="A<B>&C",
            oligarch_balance=50000,
            potential_loot=3000,
        )
    body = "\n".join(mock_push.call_args.kwargs["body_lines"])
    assert "3–5 пролетариев" in body
    assert "25,000 ₪" in body
    assert "&lt; 5,000 ₪" not in body
    assert "A&lt;B&gt;&amp;C" in body


@pytest.mark.asyncio
async def test_push_market_whale_raid_escape_html_and_forward_markup():
    custom_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Go", callback_data="x")]])
    assert event_push_engine._build_deeplink("", "duel_open") == "https://t.me/dvach_chatbot"

    with patch("event_push_engine.push_event_to_board", new_callable=AsyncMock, return_value=1) as mock_push:
        await event_push_engine.push_market_event(
            bot=MagicMock(),
            board_id="b",
            event_text="Крах &amp; рост цен > 10%",
            reply_markup=custom_kb,
            start_payload="mkt_1",
            event_id="mkt_ev_1",
        )
    kw = mock_push.call_args.kwargs
    body = "\n".join(kw["body_lines"])
    assert "&gt; 10%" in body
    assert "…" not in body
    assert kw["reply_markup"] is custom_kb
    assert kw["start_payload"] == "mkt_1"
    assert kw["event_id"] == "mkt_ev_1"

    with patch("event_push_engine.push_event_to_board", new_callable=AsyncMock, return_value=1) as mock_push:
        await event_push_engine.push_whale_drop(
            bot=MagicMock(),
            board_id="b",
            winner_anon_id="W<1>",
            tier_name="T&2",
            item_title="Item<X>",
            burned_to_abu=35000,
            reply_markup=custom_kb,
            start_payload="ws_1",
            event_id="ws_ev_1",
        )
    kw = mock_push.call_args.kwargs
    body = "\n".join(kw["body_lines"])
    assert "W&lt;1&gt;" in body and "T&amp;2" in body and "Item&lt;X&gt;" in body
    assert "/whale_safe" in body
    assert kw["reply_markup"] is custom_kb
    assert kw["event_id"] == "ws_ev_1"

    with patch("event_push_engine.push_event_to_board", new_callable=AsyncMock, return_value=1) as mock_push:
        await event_push_engine.push_raid_success(
            bot=MagicMock(),
            board_id="b",
            target_anon_id="O<Z>",
            confiscated=10000,
            per_voter=600,
            reply_markup=custom_kb,
            event_id="raid_done_1",
        )
    body = "\n".join(mock_push.call_args.kwargs["body_lines"])
    assert "O&lt;Z&gt;" in body
    assert "/raid_oligarch" in body
    assert mock_push.call_args.kwargs["event_id"] == "raid_done_1"


@pytest.mark.asyncio
async def test_push_event_uses_dice_and_ttt_labels(isolated_test_db):
    event_push_engine._user_event_cooldowns.clear()
    event_push_engine._user_event_instance_ts.clear()
    mock_bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    with patch.object(event_push_engine, "_SEND_DELAY_SEC", 0.0), \
         patch("common.db_pool.get_pool", return_value=isolated_test_db):
        await event_push_engine.push_event_to_board(
            bot=mock_bot, board_id="b", event_type="dice_open", headline="D", body_lines=["b"], user_ids=[27010]
        )
        await event_push_engine.push_event_to_board(
            bot=mock_bot, board_id="b", event_type="ttt_open", headline="T", body_lines=["b"], user_ids=[27011]
        )
    dice_btn = mock_bot.send_message.call_args_list[0].kwargs["reply_markup"].inline_keyboard[0][0].text
    ttt_btn = mock_bot.send_message.call_args_list[1].kwargs["reply_markup"].inline_keyboard[0][0].text
    assert "кости" in dice_btn.lower()
    assert "крестики" in ttt_btn.lower()


# =============================================================================
# 2. bank_engine
# =============================================================================

def test_bank_hub_kb_has_back_crosslinks_and_launder_toggle():
    kb_clean = bank_engine.build_bank_hub_kb(dirty_balance=0.0)
    cbs_clean = _all_cbs(kb_clean)
    texts_clean = " ".join(_all_texts(kb_clean)).lower()
    assert "назад" in texts_clean
    assert "shub:economy" in cbs_clean
    assert "menu_main" in cbs_clean
    assert "auc_page:1" in cbs_clean
    assert "bet:hub" in cbs_clean
    assert "work_hub" in cbs_clean
    assert "market_main_hub" in cbs_clean
    assert "shop_main_hub" in cbs_clean
    assert "launder_hub" not in cbs_clean

    kb_dirty = bank_engine.build_bank_hub_kb(dirty_balance=50.0)
    assert "launder_hub" in _all_cbs(kb_dirty)


def test_bank_dashboard_shows_tax_holiday_and_fits_caption():
    with patch("bank_engine.is_tax_holiday_active", return_value=True):
        text, _ = bank_engine.build_bank_dashboard_view(
            wallet_balance=1000.0,
            total_principal=5000.0,
            total_accrued=12.5,
            deposits=[
                {"id": 1, "tier_id": "sych", "principal": 2000.0, "accrued_interest": 5.0, "is_locked": False, "remaining_lock_sec": 0},
                {"id": 2, "tier_id": "skuf", "principal": 3000.0, "accrued_interest": 7.5, "is_locked": True, "remaining_lock_sec": 3600},
            ],
        )
    assert "Налоговые каникулы" in text
    assert len(text) <= 900


@pytest.mark.asyncio
async def test_cb_bank_withdraw_confirm_reports_unlocked_and_default_honestly():
    cb = MagicMock()
    cb.data = "bank_withdraw_confirm:42"
    cb.from_user = SimpleNamespace(id=27100)
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=-100999)
    cb.message.message_id = 500
    cb.answer = AsyncMock()

    with patch("common.bot_helpers.check_menu_owner", return_value=True), \
         patch("common.bot_helpers.safe_callback_answer", new_callable=AsyncMock) as mock_ans, \
         patch("bank_engine.get_pool", new_callable=AsyncMock), \
         patch("bank_engine._get_bank_wanted_stars", new_callable=AsyncMock, return_value=0), \
         patch("bank_engine._render_bank_view", new_callable=AsyncMock) as mock_render, \
         patch("bank_engine.withdraw_bank_deposit", new_callable=AsyncMock, return_value=(True, 1075.0, 1000.0, 75.0, 0.0, False, "")):
        await bank_engine.cb_bank_withdraw_confirm(cb, board_id="b", original_user_id=27100)
    unlocked_text = mock_render.call_args.args[1]
    assert "УЖЕ РАЗБЛОКИРОВАН" in unlocked_text
    assert "Штраф не удержан" in unlocked_text
    assert "аннулированы" not in unlocked_text

    with patch("common.bot_helpers.check_menu_owner", return_value=True), \
         patch("common.bot_helpers.safe_callback_answer", new_callable=AsyncMock), \
         patch("bank_engine.get_pool", new_callable=AsyncMock), \
         patch("bank_engine._get_bank_wanted_stars", new_callable=AsyncMock, return_value=0), \
         patch("bank_engine._render_bank_view", new_callable=AsyncMock) as mock_render, \
         patch("bank_engine.withdraw_bank_deposit", new_callable=AsyncMock, return_value=(True, 530.0, 1000.0, 0.0, 530.0, True, "")):
        await bank_engine.cb_bank_withdraw_confirm(cb, board_id="b", original_user_id=27100)
    raid_text = mock_render.call_args.args[1]
    assert "ОБЛАВА ОБЭП" in raid_text
    assert "Конфисковано" in raid_text


@pytest.mark.asyncio
async def test_cmd_withdraw_tracks_locked_warn_owner_and_shows_obep_note():
    uid = 27105
    sent_warn = SimpleNamespace(chat=SimpleNamespace(id=-100555), message_id=9001)
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=uid)
    msg.chat = SimpleNamespace(id=-100555)
    msg.text = "/withdraw 77"
    msg.answer = AsyncMock(return_value=sent_warn)

    locked_dep = [{
        "id": 77,
        "tier_id": "skuf",
        "tier_name": "Депозит Скуфа",
        "principal": 1000.0,
        "accrued_interest": 25.0,
        "is_locked": True,
        "remaining_lock_sec": 3600,
    }]
    with patch("bank_engine.get_pool", new_callable=AsyncMock), \
         patch("common.bot_helpers._get_user_active_items", new_callable=AsyncMock, return_value={}), \
         patch("bank_engine.get_user_bank_summary", new_callable=AsyncMock, return_value=(1000.0, 25.0, locked_dep)):
        await bank_engine.cmd_withdraw(msg, board_id="b")
    assert get_menu_owner(sent_warn) == uid
    assert "-30.00 ₪" in msg.answer.call_args.args[0]

    ready_dep = [{
        "id": 78,
        "tier_id": "mmm_abu",
        "tier_name": "МММ Абу",
        "principal": 1000.0,
        "accrued_interest": 60.0,
        "is_locked": False,
        "remaining_lock_sec": 0,
    }]
    msg.answer.reset_mock()
    msg.text = "/withdraw 78"
    with patch("bank_engine.get_pool", new_callable=AsyncMock), \
         patch("common.bot_helpers._get_user_active_items", new_callable=AsyncMock, return_value={}), \
         patch("bank_engine.get_user_bank_summary", new_callable=AsyncMock, return_value=(1000.0, 60.0, ready_dep)), \
         patch("bank_engine.withdraw_bank_deposit", new_callable=AsyncMock, return_value=(True, 530.0, 1000.0, 0.0, 530.0, True, "")), \
         patch("bank_engine.get_user_global_balance", new_callable=AsyncMock, return_value=1530.0):
        await bank_engine.cmd_withdraw(msg, board_id="b")
    out = msg.answer.call_args.args[0]
    assert "ОБЛАВА ОБЭП" in out
    assert "1,530.00 ₪" in out


@pytest.mark.asyncio
async def test_skuf_early_withdraw_reason_and_create_deposit_wanted_decay(isolated_test_db):
    db = isolated_test_db
    uid = 27111
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, '{}')", (uid,))
    await db.commit()

    ok, dep, err = await bank_engine.create_bank_deposit(db, uid, "b", "skuf", 1000.0)
    assert ok is True, err
    with patch("bank_engine.add_to_abu_fund", new_callable=AsyncMock) as mock_abu:
        w_ok, payout, *_ = await bank_engine.withdraw_bank_deposit(db, dep["id"], uid, "b", force_early=True)
    assert w_ok is True
    assert payout == 970.0
    assert "Скуфа" in mock_abu.call_args.kwargs["reason"]
    assert "Сыча" not in mock_abu.call_args.kwargs["reason"]

    # Wanted decay clears stale 5* during create_bank_deposit
    uid2 = 27112
    stale_ai = {"wanted_stars": 5}
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 1000.0, ?)", (uid2, json.dumps(stale_ai)))
    await db.commit()

    async def fake_release(_db, _uid, _b, ai_dict, current_ts=None):
        ai_dict["wanted_stars"] = 0
        await _db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?", (json.dumps(ai_dict), _uid, _b))
        return True

    with patch("criminal_syndicate_engine.check_and_release_sentence_served", side_effect=fake_release):
        ok2, dep2, err2 = await bank_engine.create_bank_deposit(db, uid2, "b", "sych", 200.0)
    assert ok2 is True, err2
    assert dep2 is not None


@pytest.mark.asyncio
async def test_handle_chat_deposit_amount_escapes_untrusted_html():
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=27120)
    msg.chat = SimpleNamespace(id=-100777)
    msg.text = "200"
    msg.answer = AsyncMock()

    with patch("bank_engine.get_pool", new_callable=AsyncMock), \
         patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
         patch("common.bot_helpers.check_user_is_muted", new_callable=AsyncMock, return_value=False), \
         patch("bank_engine.get_user_global_balance", new_callable=AsyncMock, return_value=5000.0), \
         patch("bank_engine.create_bank_deposit", new_callable=AsyncMock, return_value=(False, None, "<script>alert(1)</script>")):
        await bank_engine.handle_chat_deposit_amount(msg, {"tier_id": "sych", "board_id": "b"}, "200", "sych", board_id="b")
    sent = msg.answer.call_args.args[0]
    assert "<script>" not in sent
    assert "&lt;script&gt;" in sent


# =============================================================================
# 3. wardrobe_engine
# =============================================================================

def test_degrade_skips_expired_equipped_gear():
    now = int(time.time())
    items = {
        "equipped_head": "hat_tinfoil",
        "tinfoil_until": now - 600,
        "hat_tinfoil_durability": 100.0,
        "equipped_torso": "body_cloak",
        "body_cloak_expires": now + 3600,
        "body_cloak_durability": 100.0,
    }
    applied, alerts = wardrobe_engine.degrade_equipped_gear_on_combat(items, action="shoot", damage_pct=0.10)
    assert applied is True
    # Expired head slot MUST stay untouched; active torso absorbs the wear
    assert items["hat_tinfoil_durability"] == 100.0
    assert items["body_cloak_durability"] == 90.0
    assert all("hat_tinfoil" not in a for a in alerts)

    # Work wear also ignores expired gear
    exp_only = {
        "equipped_head": "hat_bag",
        "hat_bag_expires": now - 10,
        "hat_bag_durability": 50.0,
    }
    w_applied, w_alerts = wardrobe_engine.degrade_equipped_gear_on_work(exp_only, shift_risk=1.0, damage_pct=0.10)
    assert w_applied is False
    assert w_alerts == []
    assert exp_only["hat_bag_durability"] == 50.0


def test_equip_broken_and_repair_expired_warn_user():
    now = int(time.time())
    items = {
        "owned_hat_helmet": True,
        "hat_helmet_expires": now + 3600,
        "hat_helmet_durability": 0.0,
        "hat_helmet_broken": True,
    }
    ok, msg = wardrobe_engine.equip_item(items, "hat_helmet")
    assert ok is True
    assert "Сломано" in msg
    assert "/repair hat_helmet" in msg
    assert len(msg) <= 190

    expired_broken = {
        "owned_hat_helmet": True,
        "hat_helmet_expires": now - 3600,
        "hat_helmet_durability": 20.0,
    }
    r_ok, r_msg, r_cost = wardrobe_engine.repair_wardrobe_item(expired_broken, "hat_helmet", user_balance=5000.0)
    assert r_ok is True
    assert r_cost > 0
    assert "Срок истёк" in r_msg
    assert "/shop" in r_msg


# =============================================================================
# 4. lootbox_engine
# =============================================================================

def test_apply_lootbox_reward_preserves_permanent_head_gear():
    now = int(time.time())
    inv = {
        "owned_hat_golden_foil": True,
        "hat_golden_foil_is_permanent": True,
        "hat_golden_foil_durability": 100.0,
        "equipped_head": "hat_golden_foil",
    }

    # Timed hat_bag drop must NOT displace permanent hat_golden_foil
    inv, _, note1 = lootbox_engine.apply_lootbox_reward(
        inv, {"item_id": "hat_bag", "dur_hours": 168, "slot": "head"}, 0, case_type="trash"
    )
    assert inv["equipped_head"] == "hat_golden_foil"
    assert inv["owned_hat_bag"] is True
    assert "/wardrobe" in (note1 or "")

    # 6h tinfoil drop must stack protection timers WITHOUT displacing hat_golden_foil
    inv, _, note2 = lootbox_engine.apply_lootbox_reward(
        inv, {"tinfoil_hat": now + 6 * 3600, "tinfoil_until": now + 6 * 3600, "equipped_head": "hat_tinfoil"}, 0, case_type="trash"
    )
    assert inv["equipped_head"] == "hat_golden_foil"
    assert inv["tinfoil_until"] >= now + 5 * 3600
    assert inv["lootbox_pity_counter"] == 0
    assert "/wardrobe" in (note2 or "")


def test_apply_lootbox_reward_short_duration_hours_and_debounce_prune():
    inv = {}
    inv, _, note = lootbox_engine.apply_lootbox_reward(
        inv, {"item_id": "hat_tinfoil", "dur_hours": 6, "slot": "head"}, 0, case_type="trash"
    )
    assert "+6 ч." in (note or "")
    assert "+0 дней" not in (note or "")

    lootbox_engine.user_lootbox_last_action.clear()
    old_ts = time.time() - 500.0
    for i in range(2005):
        lootbox_engine.user_lootbox_last_action[i] = old_ts
    allowed, _ = lootbox_engine.check_lootbox_debounce(999999, min_interval=1.0)
    assert allowed is True
    assert len(lootbox_engine.user_lootbox_last_action) < 10


def test_lootbox_reward_action_keyboard_and_pity_in_result_card():
    kb = lootbox_engine.get_lootbox_reward_action_keyboard(
        payload={"item_id": "hat_bag", "slot": "head"},
        case_type="trash",
        sellable_item_id="hat_bag",
        active_items={},
    )
    cbs = _all_cbs(kb)
    assert "wardrobe_equip_hat_bag" in cbs
    assert "wardrobe_dressing_room" in cbs
    assert "market_sell_item:hat_bag" in cbs
    assert "shop_buy_lootbox_trash" in cbs
    assert "shop_cat_lootbox" in cbs
    assert "shop_main_hub" in cbs
    assert "menu_main" in cbs

    kb_eq = lootbox_engine.get_lootbox_reward_action_keyboard(
        payload={"item_id": "hat_bag", "slot": "head"},
        case_type="gold",
        active_items={"equipped_head": "hat_bag"},
    )
    cbs_eq = _all_cbs(kb_eq)
    assert "wardrobe_equip_hat_bag" not in cbs_eq
    assert "wardrobe_dressing_room" in cbs_eq
    assert "shop_buy_lootbox_gold" in cbs_eq

    card = lootbox_engine.format_lootbox_result_card(
        case_name="Мусорный пакет",
        tier="⚪ Обычный",
        item_title="Бычок",
        item_desc="Тест",
        cashback_amount=10,
        balance_after=250,
        active_items={"lootbox_pity_counter": 4},
    )
    assert "Гарант гардероба: 4/10" in card
