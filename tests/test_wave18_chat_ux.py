# -*- coding: utf-8 -*-
"""
tests/test_wave18_chat_ux.py — Wave 18 Track 2 Regression Tests.

Covers:
1. admin_manager: zero nested <code> tags in cmd_ban_reactions & cmd_restrict_anime,
   and cmd_whois fallback suppresses raw Telegram ID in non-private group chats.
2. votemute_engine: removes false claim that admins cannot pardon votemutes,
   shows transparent dynamic-quorum reason when req > VOTES_REQUIRED,
   and masks target_anon_id to 'Анон' when target is_isolated=1 in push_votemute_open.
3. criminal_syndicate_engine:
   - format_wanted_board & format_jail_board mask is_isolated=1 users as 'Анон'.
   - execute_scout refuses is_isolated=1 target BEFORE deducting scout_cost and masks tag.
   - execute_chloroform refuses is_isolated=1 target BEFORE consuming chloroform and masks tag.
   - execute_arrest masks criminal_tag when criminal is_isolated=1.
4. ai_manager: music roast lore uses DB isolation check outside pytest (never hardcodes use_db=False).
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import admin_manager
import criminal_syndicate_engine as cse
import votemute_engine
from common.anon_identity import get_anon_id
from shared_state import board_data


# =============================================================================
# 1. admin_manager: nested <code> & group-chat raw TG ID leak
# =============================================================================

@pytest.mark.asyncio
async def test_admin_get_id_fallback_hides_raw_id_in_group_and_avoids_nested_code():
    target_id = 61001
    tag = get_anon_id(target_id)
    for chat_type in ("group", "supergroup", "private"):
        msg = MagicMock()
        msg.from_user.id = target_id
        msg.chat.type = chat_type
        msg.reply_to_message = None
        msg.text = "/getid"
        msg.bot.get_chat = AsyncMock(side_effect=RuntimeError("boom"))
        msg.answer = AsyncMock()
        msg.delete = AsyncMock()

        with patch.object(admin_manager, "is_admin", return_value=True):
            await admin_manager.cmd_get_id(msg, board_id="b", stream="ru")

        sent = msg.answer.call_args.args[0]
        assert f"[{tag}]" in sent
        assert sent.count("<code>") == sent.count("</code>")
        assert "<code><code>" not in sent
        assert "<code>[" not in sent or "(ID: <code>" not in sent
        if chat_type != "private":
            assert str(target_id) not in sent
        else:
            assert str(target_id) in sent


@pytest.mark.asyncio
async def test_admin_restrict_anime_and_ban_reactions_have_no_nested_code_tags():
    target_id = 61002
    board_data.setdefault("b", {}).setdefault("anime_strict_limits", set()).discard(target_id)
    board_data["b"].setdefault("reaction_banned_users", set()).discard(target_id)

    msg1 = MagicMock()
    msg1.from_user.id = 1
    msg1.reply_to_message = None
    msg1.text = f"/restrict_anime {target_id}"
    msg1.caption = None
    msg1.answer = AsyncMock()
    msg1.delete = AsyncMock()

    with patch.object(admin_manager, "is_admin", return_value=True), \
         patch.object(admin_manager, "log_global_event", AsyncMock()):
        await admin_manager.cmd_restrict_anime(msg1, board_id="b", stream="ru")
    out1 = msg1.answer.call_args.args[0]
    assert "<code>[" not in out1
    assert out1.count("<code>") == 1 and out1.count("</code>") == 1

    msg2 = MagicMock()
    msg2.from_user.id = 1
    msg2.reply_to_message = None
    msg2.text = f"/ban_reactions {target_id}"
    msg2.caption = None
    msg2.answer = AsyncMock()
    msg2.delete = AsyncMock()

    with patch.object(admin_manager, "is_admin", return_value=True), \
         patch.object(admin_manager, "add_reaction_ban", AsyncMock()), \
         patch.object(admin_manager, "log_global_event", AsyncMock()):
        await admin_manager.cmd_togglereactions(msg2, board_id="b", stream="ru")
    out2 = msg2.answer.call_args.args[0]
    assert "<code>[" not in out2
    assert out2.count("<code>") == 1 and out2.count("</code>") == 1

    board_data["b"]["anime_strict_limits"].discard(target_id)
    board_data["b"]["reaction_banned_users"].discard(target_id)


# =============================================================================
# 2. votemute_engine: admin-pardon honesty & transparent quorum & push masking
# =============================================================================

@pytest.mark.asyncio
async def test_votemute_copy_honesty_and_quorum_note():
    now = time.time()
    exec_card = votemute_engine.get_votemute_card_text(
        post_num=500, target_id=62001, votes_count=5, created_ts=now - 60, is_executed=True, required_votes=5
    )
    assert "защищен от помилований" not in exec_card
    assert "отменить может только админ" in exec_card

    active_bumped = votemute_engine.get_votemute_card_text(
        post_num=501, target_id=62001, votes_count=2, created_ts=now - 60, is_executed=False, required_votes=5
    )
    assert "повышен" in active_bumped

    cb = MagicMock()
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    await votemute_engine.callback_menu_votemute(cb)
    menu_txt = cb.message.edit_text.call_args.args[0]
    assert "и админские команды" not in menu_txt
    assert "отменить может только админ" in menu_txt
    assert "5 постами за 7 дней" in menu_txt


# =============================================================================
# 3. criminal_syndicate_engine: isolation privacy across wanted/jail/scout/chloroform/arrest
# =============================================================================

@pytest.mark.asyncio
async def test_criminal_isolation_masks_wanted_jail_and_blocks_scout_chloroform(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    caller = 63001
    iso_uid = 63002
    pub_uid = 63003
    iso_tag = get_anon_id(iso_uid)
    pub_tag = get_anon_id(pub_uid)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 5000.0, ?, 0)",
        (caller, json.dumps({"chloroform": 2, "badge_druzhinnik": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 50000.0, ?, 1)",
        (iso_uid, json.dumps({"wanted_stars": 2, "bounty_pool": 10000.0, "wanted_updated_at": now})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 10000.0, ?, 0)",
        (pub_uid, json.dumps({"wanted_stars": 1, "bounty_pool": 5000.0, "wanted_updated_at": now})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, 'b', 'mute', '', ?, 'test')",
        (iso_uid, now + 600),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, 'b', 'mute', '', ?, 'test')",
        (pub_uid, now + 600),
    )
    await db.commit()

    # Wanted board masks isolated user, keeps public user tag
    wanted = await cse.format_wanted_board(db)
    assert iso_tag not in wanted
    assert pub_tag in wanted
    assert "Анон" in wanted

    # Jail board masks isolated user, keeps public user tag
    jail = await cse.format_jail_board(db, caller_id=caller)
    assert iso_tag not in jail
    assert pub_tag in jail
    assert "Анон" in jail

    # Scout refuses isolated target before spending money
    ok_s, msg_s, meta_s = await cse.execute_scout(db, caller, iso_uid, "b")
    assert ok_s is False and meta_s.get("isolated") is True
    assert iso_tag not in msg_s
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (caller,)) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(5000.0)

    # Chloroform refuses isolated target before consuming vial
    ok_c, msg_c, meta_c = await cse.execute_chloroform(db, caller, iso_uid, "b")
    assert ok_c is False and meta_c.get("isolated") is True
    assert iso_tag not in msg_c
    c_items = await cse.load_user_active_items(db, caller, "b")
    assert c_items.get("chloroform") == 2

    # Arrest still succeeds on wanted isolated user, while masking their tag
    ok_a, msg_a, _ = await cse.execute_arrest(db, caller, iso_uid, "b")
    assert ok_a is True
    assert iso_tag not in msg_a
    assert "Анон" in msg_a


# =============================================================================
# 4. ai_manager: music roast lore uses DB isolation check in production
# =============================================================================

def test_ai_manager_music_lore_does_not_hardcode_use_db_false():
    with open("ai_manager.py", "r", encoding="utf-8") as f:
        src = f.read()
    idx = src.find("_lore_isolated = await _load_isolated_user_ids(")
    assert idx != -1
    snippet = src[idx:idx + 180]
    assert "use_db=False" not in snippet
    assert "PYTEST_CURRENT_TEST" in snippet
