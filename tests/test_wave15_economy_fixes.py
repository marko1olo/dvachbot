# -*- coding: utf-8 -*-
"""Wave 15 targeted regression tests for Track B economy fixes."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import auction_engine
import bank_engine
import common.bot_helpers as bot_helpers
import common.daily_quests_engine as dqe
import common.database as db_mod
import common.db_pool as db_pool
import common.work_engine as work_engine
import economy_extension
import market_engine
import wardrobe_engine


def _make_msg(user_id: int, text: str, reply_msg_id: int | None = None, chat_id: int | None = None):
    m = MagicMock()
    m.from_user = SimpleNamespace(id=user_id, is_bot=False)
    m.chat = SimpleNamespace(id=chat_id or user_id, type="private")
    m.text = text
    m.caption = None
    m.board_id = "b"
    m.reply_to_message = SimpleNamespace(message_id=reply_msg_id, from_user=None) if reply_msg_id else None
    m.reply = AsyncMock()
    m.answer = AsyncMock()
    m.bot = SimpleNamespace(send_message=AsyncMock())
    return m


def _make_cb(user_id: int, data: str):
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, is_bot=False)
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = SimpleNamespace(send_message=AsyncMock())
    msg = MagicMock()
    msg.chat = SimpleNamespace(id=user_id)
    msg.message_id = 101
    msg.photo = None
    msg.caption = None
    msg.edit_text = AsyncMock()
    msg.edit_caption = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    cb.message = msg
    return cb


@pytest.mark.asyncio
async def test_ai_heist_does_not_leak_admin_status(isolated_test_db):
    db = isolated_test_db
    attacker_id = 915001
    admin_target_id = 915002
    # Give attacker no knife_gun; if is_admin(target_id) short-circuit still existed, it would leak first.
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000, 100, '{}')",
        (attacker_id,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000, 100, '{}')",
        (admin_target_id,),
    )

    msg = _make_msg(attacker_id, "/ai_heist steal wallet", reply_msg_id=55)
    with patch.object(db_pool, "get_pool", AsyncMock(return_value=db)), \
         patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(economy_extension, "get_reply_target", AsyncMock(return_value=admin_target_id)), \
         patch.object(bot_helpers, "is_admin", side_effect=lambda uid, bid=None: uid == admin_target_id), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=False)):
        await economy_extension.cmd_heist(msg, board_id="b")

    replied = msg.reply.call_args[0][0]
    assert "растворилась в тенях" not in replied.lower()
    assert "Заточки" in replied


@pytest.mark.asyncio
async def test_daily_quests_claim_cross_board_sync_and_lootbox_rescue(isolated_test_db):
    db = isolated_test_db
    uid = 915010
    today = dqe._get_current_date_str()
    ready_dq = {
        "date": today,
        "claimed": False,
        "reward_cash": 7500,
        "reward_item": "trash_lootbox",
        "quests": [
            {"id": "work_shifts", "title": "q1", "target": 2, "progress": 2},
            {"id": "side_hustle", "title": "q2", "target": 1, "progress": 1},
            {"id": "risk_action", "title": "q3", "target": 1, "progress": 1},
        ],
    }
    b_items = {"daily_quests": ready_dq, "inventory": {"trash_lootbox": 2, "beer_cap": 1}}
    sex_items = {"daily_quests": dict(ready_dq, claimed=False)}
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, ?)",
        (uid, json.dumps(b_items)),
    )
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('sex', 'sex', 'sex')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'sex', 0, ?)",
        (uid, json.dumps(sex_items)),
    )

    cb_b = _make_cb(uid, "work_claim_quests")
    cb_sex = _make_cb(uid, "work_claim_quests")
    with patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(bot_helpers, "check_menu_owner", return_value=True), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=False)), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)):
        await economy_extension.cb_work_claim_quests(cb_b, board_id="b", original_user_id=uid)
        await economy_extension.cb_work_claim_quests(cb_sex, board_id="sex", original_user_id=uid)

    bal = await db_mod.get_user_global_balance(db, uid)
    assert bal == 7500.0

    async with db.execute("SELECT board_id, active_items FROM Users WHERE user_id = ? ORDER BY board_id", (uid,)) as cur:
        rows = {r[0]: json.loads(r[1]) for r in await cur.fetchall()}

    # 2 rescued from legacy inventory + 1 new reward = 3 top-level lootbox_trash; unrelated beer_cap preserved
    assert rows["b"]["lootbox_trash"] == 3
    assert rows["sex"]["lootbox_trash"] == 3
    assert "trash_lootbox" not in rows["b"].get("inventory", {})
    assert rows["b"]["inventory"]["beer_cap"] == 1
    assert rows["b"]["daily_quests"]["claimed"] is True
    assert rows["sex"]["daily_quests"]["claimed"] is True


@pytest.mark.asyncio
async def test_bank_haircut_shaves_zero_principal_zombie_and_accrued_interest(isolated_test_db):
    db = isolated_test_db
    uid = 915020
    now = time.time()
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, '{}')", (uid,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (91501, ?, 'b', 'mmm_abu', 0.0, 0.06, ?, ?, ?, 1000000.0, 'active')
        """,
        (uid, now - 10 * 86400, now - 9 * 86400, now - 86400),
    )
    res = await bank_engine.execute_abu_bank_haircut(db, haircut_pct=0.40, threshold=500_000.0, dry_run=False)
    assert res["status"] == "success"
    assert res["affected_deposits_count"] == 1
    assert res["total_confiscated"] == pytest.approx(400_000.0, abs=0.01)
    async with db.execute("SELECT principal, accrued_interest FROM BankDeposits WHERE id = 91501") as cur:
        p, a = await cur.fetchone()
    assert p == 0.0
    assert a == pytest.approx(600_000.0, abs=0.01)


def test_bank_skuf_label_and_preset_dedupe():
    assert "Скуфа" in bank_engine.BANK_TIERS["skuf"]["name"]
    assert "Скуфа" in bank_engine.BANK_TIERS["skuf"]["short_name"]
    assert "Сыча" not in bank_engine.BANK_TIERS["skuf"]["name"]

    _txt, kb_poor = bank_engine.build_deposit_presets_kb("mmm_abu", wallet_balance=10.0)
    assert len(kb_poor.inline_keyboard[0]) == 1
    assert "Мин." in kb_poor.inline_keyboard[0][0].text

    _txt2, kb_exact = bank_engine.build_deposit_presets_kb("sych", wallet_balance=10.0)
    assert len(kb_exact.inline_keyboard[0]) == 1


def test_wardrobe_and_work_honest_copy():
    assert "не влияет на RTP" in wardrobe_engine.CLOTHING_CATALOG["face_thug_glasses"]["desc"]
    assert "на RTP казино не влияет" in wardrobe_engine.CLOTHING_CATALOG["face_cyber_visor"]["desc"]
    assert "в постах" not in wardrobe_engine.SET_BONUSES["set_oligarch"]["bonus_desc"]
    assert "в постах" not in wardrobe_engine.SET_BONUSES["set_cyber_syndicate"]["bonus_desc"]
    assert "выигрышу в казино" not in wardrobe_engine.SET_BONUSES["set_neo"]["bonus_desc"]

    for jid in ("zog_chairman", "dvach_creator"):
        r_min, r_max = work_engine.WORK_VACANCIES[jid]["reward_range"]
        assert r_min <= r_max <= work_engine.MAX_SHIFT_REWARD_CAP


@pytest.mark.asyncio
async def test_whale_safe_blocks_isolated_and_shadow_muted(isolated_test_db):
    db = isolated_test_db
    uid = 915030
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, is_isolated, active_items) VALUES (?, 'b', 500000, 1, '{}')",
        (uid,),
    )
    msg = _make_msg(uid, "/whale_safe")
    with patch.object(auction_engine, "get_pool", AsyncMock(return_value=db)), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)), \
         patch.object(auction_engine, "buy_whale_safe", AsyncMock()) as mock_buy:
        await auction_engine.cmd_whale_safe(msg, board_id="b")
    mock_buy.assert_not_awaited()
    assert "самоизоляции" in msg.reply.call_args[0][0]

    msg2 = _make_msg(uid, "/whale_safe")
    with patch.object(auction_engine, "get_pool", AsyncMock(return_value=db)), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=True)), \
         patch.object(auction_engine, "buy_whale_safe", AsyncMock()) as mock_buy2:
        await auction_engine.cmd_whale_safe(msg2, board_id="b")
    mock_buy2.assert_not_awaited()
    msg2.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_market_save_active_items_preserves_sibling_board_local_keys(isolated_test_db):
    db = isolated_test_db
    uid = 915040
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 1000, ?)",
        (uid, json.dumps({"knife_gun": True, "board_only_b": "keep_b"})),
    )
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('sex', 'sex', 'sex')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'sex', 1000, ?)",
        (uid, json.dumps({"knife_gun": True, "board_only_sex": "keep_sex"})),
    )
    await market_engine._save_user_active_items(db, uid, "b", {"knife_gun": False, "board_only_b": "keep_b"})
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'sex'", (uid,)) as cur:
        sex_ai = json.loads((await cur.fetchone())[0])
    assert sex_ai["knife_gun"] is False
    assert sex_ai["board_only_sex"] == "keep_sex"
