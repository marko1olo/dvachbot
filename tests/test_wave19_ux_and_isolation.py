# -*- coding: utf-8 -*-
"""
tests/test_wave19_ux_and_isolation.py — Wave 19 Track 2 Regression Tests.

Covers:
1. economy_extension.cmd_heist (/ai_heist) blocks self-isolated caller AND target
   before spending knife, setting combat cooldown, or sending victim DM.
2. economy_extension.cb_work_action / cb_work_claim_quests respect cross-board
   is_isolated=1 via canonical get_isolated_user_ids with sharper /b/ mute copy.
3. criminal_syndicate_engine.execute_arrest masks isolated criminal/officer cleanly
   WITHOUT ugly '[<code>Анон</code>]' or '[Анон]' artifacts.
4. No nested <code> tags across criminal_syndicate_engine, admin_manager, votemute_engine,
   and economy_extension.
"""

from __future__ import annotations

import json
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.bot_helpers as bot_helpers
import common.database as db_mod
import criminal_syndicate_engine as cse
import economy_extension
from common.anon_identity import get_anon_id
from shared_state import get_combat_cooldown_remaining, set_combat_cooldown


def _make_msg(uid: int, text: str, reply_msg_id: int = 10) -> MagicMock:
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=uid, is_bot=False)
    msg.chat = SimpleNamespace(id=uid, type="private")
    msg.text = text
    msg.caption = None
    msg.reply_to_message = SimpleNamespace(message_id=reply_msg_id)
    msg.reply = AsyncMock()
    msg.answer = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_ai_heist_blocks_isolated_caller_and_target_without_cd_or_dm(isolated_test_db):
    db = isolated_test_db
    caller = 919001
    iso_target = 919002
    iso_caller = 919003
    pub_target = 919004

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 5000, 100, ?, 0)",
        (caller, json.dumps({"knife_gun": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 9000, 100, '{}', 1)",
        (iso_target,),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 5000, 100, ?, 1)",
        (iso_caller, json.dumps({"knife_gun": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 9000, 100, '{}', 0)",
        (pub_target,),
    )
    await db.commit()
    set_combat_cooldown(caller, 0)
    set_combat_cooldown(iso_caller, 0)

    # 1. Isolated target rejected cleanly before CD / knife / DM
    msg1 = _make_msg(caller, "/ai_heist steal")
    with patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(economy_extension, "get_reply_target", AsyncMock(return_value=iso_target)), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=False)):
        await economy_extension.cmd_heist(msg1, board_id="b")

    reply1 = msg1.reply.call_args.args[0]
    assert "самоизоляции" in reply1
    assert get_anon_id(iso_target) not in reply1
    assert get_combat_cooldown_remaining(caller) == 0
    msg1.bot.send_message.assert_not_awaited()

    # 2. Isolated caller rejected cleanly before CD / knife / DM
    msg2 = _make_msg(iso_caller, "/ai_heist steal")
    with patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(economy_extension, "get_reply_target", AsyncMock(return_value=pub_target)), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=False)):
        await economy_extension.cmd_heist(msg2, board_id="b")

    reply2 = msg2.reply.call_args.args[0]
    assert "самоизоляции" in reply2
    assert get_combat_cooldown_remaining(iso_caller) == 0
    msg2.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_work_callbacks_cross_board_isolation_and_mute_copy(isolated_test_db):
    db = isolated_test_db
    uid = 919010
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', 'sex')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, is_isolated) VALUES (?, 'b', 0)", (uid,)
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, is_isolated) VALUES (?, 'sex', 1)", (uid,)
    )
    await db.commit()

    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid)
    cb.data = "work_bottles"
    cb.answer = AsyncMock()
    with patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(bot_helpers, "check_menu_owner", return_value=True), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=False)):
        await economy_extension.cb_work_action(cb, board_id="b")

    toast = cb.answer.call_args.args[0]
    assert "самоизоляции" in toast
    assert "/isolation" in toast

    cb_mute = MagicMock()
    cb_mute.from_user = SimpleNamespace(id=uid)
    cb_mute.data = "work_claim_quests"
    cb_mute.answer = AsyncMock()
    with patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(bot_helpers, "check_menu_owner", return_value=True), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=True)):
        await economy_extension.cb_work_claim_quests(cb_mute, board_id="b")

    mute_toast = cb_mute.answer.call_args.args[0]
    assert "в муте" in mute_toast
    assert "Операция отклонена" not in mute_toast


@pytest.mark.asyncio
async def test_execute_arrest_masks_isolated_without_bracketed_anon(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    officer = 919020
    iso_crim = 919021
    iso_tag = get_anon_id(iso_crim)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 1000, ?, 0)",
        (officer, json.dumps({"badge_druzhinnik": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 5000, ?, 1)",
        (iso_crim, json.dumps({"wanted_stars": 2, "bounty_pool": 10000.0, "dirty_balance": 1000.0, "wanted_updated_at": now})),
    )
    await db.commit()

    ok, msg, _ = await cse.execute_arrest(db, officer, iso_crim, "b")
    assert ok is True
    assert iso_tag not in msg
    assert "[<code>Анон</code>]" not in msg
    assert "[Анон]" not in msg
    assert "преступника Анона" in msg

    async with db.execute("SELECT description FROM UserTransactions WHERE user_id = ?", (officer,)) as cur:
        descs = [r[0] for r in await cur.fetchall()]
    assert descs
    for d in descs:
        assert iso_tag not in d
        assert "[Анон]" not in d


@pytest.mark.asyncio
async def test_execute_pickpocket_masks_isolated_thief_on_fail_and_tx(isolated_test_db):
    db = isolated_test_db
    iso_thief = 919030
    victim = 919031
    thief_tag = get_anon_id(iso_thief)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 5000, 50, ?, 1)",
        (iso_thief, json.dumps({"lockpick": 2})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 5000, 50, '{}', 0)",
        (victim,),
    )
    await db.commit()

    ok, msg, _ = await cse.execute_pickpocket(db, iso_thief, victim, "b", roll=0.99)
    assert ok is False
    assert thief_tag not in msg
    assert "[<code>Анон</code>]" not in msg
    assert "[Анон]" not in msg
    async with db.execute("SELECT description FROM UserTransactions WHERE user_id = ?", (victim,)) as cur:
        v_descs = [r[0] for r in await cur.fetchall()]
    assert v_descs
    for d in v_descs:
        assert thief_tag not in d
        assert "[Анон]" not in d


def test_no_nested_code_tags_in_writable_scope():
    nested_re = re.compile(r"<code>[^<\n]*<code>|<code>\s*\[<code>")
    for fname in (
        "admin_manager.py",
        "votemute_engine.py",
        "criminal_syndicate_engine.py",
        "economy_extension.py",
        "bot_helpers.py",
    ):
        with open(fname, "r", encoding="utf-8") as f:
            for ln, line in enumerate(f, 1):
                assert not nested_re.search(line), f"Nested <code> in {fname}:{ln}: {line.strip()}"
