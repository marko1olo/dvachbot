# -*- coding: utf-8 -*-
"""
test_redteam_anonymity_fanout.py — Comprehensive Red-Team verification of:
1. Zero Raw User ID Leakage: No bare numeric IDs shown to regular users in
   bot messages (economy_extension, main.py, site_tgach).
2. Multi-Party Fanout & DM Delivery:
   - /partyvan: DM notifications to victim when saved by wardrobe (Тяги бархатные, Плащ Нео).
   - /pepperspray: Dual-channel delivery: chat announcement AND DM notification to victim
     on hit, on mirror reflection, and on helmet protection.
"""

import pytest
import asyncio
import time
import json
from unittest.mock import AsyncMock, MagicMock, patch
from aiogram import types

import main
from common.anon_identity import get_anon_id, generate_anon_name
from site_tgach.main import safe_user_hash
from tests.economy_live import live_economy, live_handler
import combat_moderation_engine as cme
import shared_state


def make_mock_message(user_id=111, chat_id=1001, text="", reply_to_message=None, message_id=999):
    msg = MagicMock(spec=types.Message)
    msg.from_user = MagicMock(id=user_id, username="testanon", is_bot=False)
    msg.chat = MagicMock(id=chat_id, type="supergroup")
    msg.message_id = message_id
    msg.text = text
    msg.caption = None
    msg.reply_to_message = reply_to_message
    msg.answer = AsyncMock()
    msg.reply = AsyncMock()
    msg.delete = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.id = 9999999
    msg.bot.send_message = AsyncMock()
    msg.bot.delete_message = AsyncMock()
    return msg


# =============================================================================
# 1. ANONYMITY AUDIT TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_economy_extension_partyvan_and_shit_no_raw_id(isolated_test_db):
    """economy_extension.py must not leak bare numeric target_id in DM to attacker."""
    import economy_extension

    attacker_id = 123456789
    target_id = 987654321
    board_id = "b"

    rep_msg = make_mock_message(user_id=target_id, message_id=10)
    cmd_msg = make_mock_message(user_id=attacker_id, message_id=11, reply_to_message=rep_msg)

    # Setup attacker and target in isolated_test_db with >= 50 posts
    active_items = {"partyvan_gun": True, "shit_gun": True}
    await isolated_test_db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, active_items, posts_count) VALUES (?, ?, ?, ?)",
        (attacker_id, board_id, json.dumps(active_items), 100)
    )
    await isolated_test_db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, active_items, posts_count) VALUES (?, ?, ?, ?)",
        (target_id, board_id, json.dumps({}), 100)
    )
    await isolated_test_db.commit()

    with patch("economy_extension.get_pool", return_value=isolated_test_db), \
         patch("economy_extension.get_reply_target", return_value=target_id):

        await economy_extension.cmd_partyvan(cmd_msg, board_id)

        # Check all send_message calls on bot
        for call_args in cmd_msg.bot.send_message.call_args_list:
            text = call_args[0][1] if len(call_args[0]) > 1 else call_args[1].get("text", "")
            # Must NOT contain raw target_id
            assert f"<code>{target_id}</code>" not in text
            if "Пативэн успешно выслан" in text:
                assert get_anon_id(target_id) in text

        # Test cmd_shit
        cmd_msg.bot.send_message.reset_mock()
        await economy_extension.cmd_shit(cmd_msg, board_id)
        for call_args in cmd_msg.bot.send_message.call_args_list:
            text = call_args[0][1] if len(call_args[0]) > 1 else call_args[1].get("text", "")
            assert f"<code>{target_id}</code>" not in text


@pytest.mark.asyncio
async def test_site_tgach_api_create_post_no_raw_id():
    """site_tgach/main.py must return safe_user_hash instead of raw numeric author_id."""
    raw_uid = 123456789
    hashed = safe_user_hash(raw_uid)

    assert hashed != str(raw_uid)
    assert len(hashed) == 12
    # Verify idempotency
    assert safe_user_hash(hashed) == hashed


# =============================================================================
# 2. MULTI-PARTY FANOUT & DM DELIVERY TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_partyvan_wardrobe_sneakers_evasion_notifies_victim_in_dm():
    """When a victim evades /partyvan via Тяги бархатные, victim must receive DM alert."""
    attacker_id = 1111
    victim_id = 2222
    board_id = "b"
    now = int(time.time())

    async with live_economy() as live:
        cme.reset_combat_moderation_state()
        shared_state.reset_combat_state()

        attacker_items = {"partyvan_gun": True}
        victim_items = {"equipped_feet": "feet_sneakers", "feet_sneakers_expires": now + 3600}

        await live.seed_user(attacker_id, 1000.0, attacker_items, posts_count=100)
        await live.seed_user(victim_id, 1000.0, victim_items, posts_count=100)
        live.aim_at(victim_id)
        msg = live.message(attacker_id)

        with patch("combat_moderation_engine.calculate_combat_duration_and_backfire", return_value=(3600, False, 0.1)), \
             patch("random.random", return_value=0.01):  # Force evasion chance (< 0.30)

            await live_handler("partyvan")(msg, board_id)

            answers = live.answers(msg)
            assert any("ТЯГИ БАРХАТНЫЕ СПАСЛИ" in a for a in answers)

            dm_calls = [
                c for c in msg.bot.send_message.call_args_list
                if (c.args and c.args[0] == victim_id) or (c.kwargs.get("chat_id") == victim_id)
            ]
            assert len(dm_calls) >= 1
            victim_dm_text = dm_calls[0].args[1] if len(dm_calls[0].args) > 1 else dm_calls[0].kwargs.get("text", "")
            assert "ТЯГИ БАРХАТНЫЕ СПАСЛИ ТЕБЯ" in victim_dm_text
            assert generate_anon_name(attacker_id) in victim_dm_text
            assert str(attacker_id) not in victim_dm_text


@pytest.mark.asyncio
async def test_partyvan_wardrobe_cloak_stealth_notifies_victim_in_dm():
    """When a victim evades /partyvan via Плащ Нео, victim must receive DM alert."""
    attacker_id = 3333
    victim_id = 4444
    board_id = "b"
    now = int(time.time())

    async with live_economy() as live:
        cme.reset_combat_moderation_state()
        shared_state.reset_combat_state()

        attacker_items = {"partyvan_gun": True}
        victim_items = {"equipped_torso": "body_cloak", "body_cloak_expires": now + 3600}

        await live.seed_user(attacker_id, 1000.0, attacker_items, posts_count=100)
        await live.seed_user(victim_id, 1000.0, victim_items, posts_count=100)
        live.aim_at(victim_id)
        msg = live.message(attacker_id)

        with patch("combat_moderation_engine.calculate_combat_duration_and_backfire", return_value=(3600, False, 0.1)), \
             patch("random.random", return_value=0.01):  # Force cloak stealth (< 0.15)

            await live_handler("partyvan")(msg, board_id)

            answers = live.answers(msg)
            assert any("ПЛАЩ НЕО СКРЫЛ ОТ ОБЛАВЫ" in a for a in answers)

            dm_calls = [
                c for c in msg.bot.send_message.call_args_list
                if (c.args and c.args[0] == victim_id) or (c.kwargs.get("chat_id") == victim_id)
            ]
            assert len(dm_calls) >= 1
            victim_dm_text = dm_calls[0].args[1] if len(dm_calls[0].args) > 1 else dm_calls[0].kwargs.get("text", "")
            assert "ПЛАЩ НЕО СПАС ТЕБЯ" in victim_dm_text
            assert generate_anon_name(attacker_id) in victim_dm_text
            assert str(attacker_id) not in victim_dm_text


@pytest.mark.asyncio
async def test_pepperspray_dual_channel_successful_hit():
    """When /pepperspray hits, chat gets announcement AND victim gets DM alert."""
    attacker_id = 5555
    victim_id = 6666
    board_id = "b"

    async with live_economy() as live:
        cme.reset_combat_moderation_state()
        shared_state.reset_combat_state()

        attacker_items = {"pepperspray_gun": True}
        victim_items = {}

        await live.seed_user(attacker_id, 1000.0, attacker_items, posts_count=100)
        await live.seed_user(victim_id, 1000.0, victim_items, posts_count=100)
        live.aim_at(victim_id)
        msg = live.message(attacker_id)

        await live_handler("pepperspray")(msg, board_id)

        # 1. Chat announcement
        chat_calls = [
            c for c in msg.bot.send_message.call_args_list
            if (c.args and c.args[0] == msg.chat.id) or (c.kwargs.get("chat_id") == msg.chat.id)
        ]
        assert len(chat_calls) >= 1
        chat_text = chat_calls[0].args[1] if len(chat_calls[0].args) > 1 else chat_calls[0].kwargs.get("text", "")
        assert "СТРУЯ В ЕБАЛО" in chat_text
        assert generate_anon_name(victim_id) in chat_text

        # 2. Victim DM
        dm_calls = [
            c for c in msg.bot.send_message.call_args_list
            if (c.args and c.args[0] == victim_id) or (c.kwargs.get("chat_id") == victim_id)
        ]
        assert len(dm_calls) >= 1
        victim_dm_text = dm_calls[0].args[1] if len(dm_calls[0].args) > 1 else dm_calls[0].kwargs.get("text", "")
        assert "В ТЕБЯ РАСПЫЛИЛИ ПЕРЦОВЫЙ БАЛЛОНЧИК" in victim_dm_text
        assert generate_anon_name(attacker_id) in victim_dm_text
        assert str(attacker_id) not in victim_dm_text


@pytest.mark.asyncio
async def test_pepperspray_dual_channel_mirror_reflection():
    """When /pepperspray reflects from Зеркало, chat gets alert AND victim gets DM."""
    attacker_id = 7771
    victim_id = 7772
    board_id = "b"
    now = int(time.time())

    async with live_economy() as live:
        cme.reset_combat_moderation_state()
        shared_state.reset_combat_state()

        attacker_items = {"pepperspray_gun": True}
        victim_items = {"reflect_shield_until": now + 3600}

        await live.seed_user(attacker_id, 1000.0, attacker_items, posts_count=100)
        await live.seed_user(victim_id, 1000.0, victim_items, posts_count=100)
        live.aim_at(victim_id)
        msg = live.message(attacker_id)

        await live_handler("pepperspray")(msg, board_id)

        # 1. Chat announcement
        chat_calls = [
            c for c in msg.bot.send_message.call_args_list
            if (c.args and c.args[0] == msg.chat.id) or (c.kwargs.get("chat_id") == msg.chat.id)
        ]
        assert len(chat_calls) >= 1
        chat_text = chat_calls[0].args[1] if len(chat_calls[0].args) > 1 else chat_calls[0].kwargs.get("text", "")
        assert "РИКОШЕТ ЗЕРКАЛЬНОГО ЩИТА" in chat_text

        # 2. Victim DM
        dm_calls = [
            c for c in msg.bot.send_message.call_args_list
            if (c.args and c.args[0] == victim_id) or (c.kwargs.get("chat_id") == victim_id)
        ]
        assert len(dm_calls) >= 1
        victim_dm_text = dm_calls[0].args[1] if len(dm_calls[0].args) > 1 else dm_calls[0].kwargs.get("text", "")
        assert "ЗЕРКАЛЬНЫЙ ЩИТ ОТРАЗИЛ ПЕРЦОВКУ" in victim_dm_text
        assert generate_anon_name(attacker_id) in victim_dm_text
        assert str(attacker_id) not in victim_dm_text


@pytest.mark.asyncio
async def test_user_manager_report_and_shadowmute_mask_raw_ids():
    """user_manager.cmd_report and cmd_shadowmute must mask numeric user IDs in messages and global logs."""
    import user_manager

    reporter_id = 91919191
    offender_id = 82828282
    mod_id = 73737373

    rep_msg = make_mock_message(user_id=reporter_id, chat_id=-100555, text="/report спам", message_id=42)
    target_msg = MagicMock()
    target_msg.message_id = 41
    target_msg.from_user = MagicMock(id=offender_id, is_bot=False)
    target_msg.text = "подозрительный пост"
    target_msg.caption = None
    rep_msg.reply_to_message = target_msg
    rep_msg.bot = MagicMock()
    rep_msg.bot.send_message = AsyncMock()
    rep_msg.delete = AsyncMock()

    with patch.dict(user_manager.BOARD_CONFIG, {"b": {"admins": {mod_id}, "name": "Бред"}}, clear=False), \
         patch.object(user_manager, "get_author_id_by_reply", new=AsyncMock(return_value=offender_id)), \
         patch.object(user_manager, "storage_lock", new=asyncio.Lock()), \
         patch.object(user_manager, "message_to_post", {(rep_msg.chat.id, 41): 123}):
        await user_manager.cmd_report(rep_msg, board_id="b", stream="ru")

    assert rep_msg.bot.send_message.called
    admin_report_text = rep_msg.bot.send_message.call_args.args[1]
    assert str(reporter_id) not in admin_report_text
    assert str(offender_id) not in admin_report_text
    assert get_anon_id(reporter_id) in admin_report_text
    assert get_anon_id(offender_id) in admin_report_text

    sm_msg = make_mock_message(user_id=mod_id, chat_id=-100555, text=f"/shadowmute {offender_id} 1h", message_id=43)
    sm_msg.delete = AsyncMock()
    mock_log = AsyncMock()
    with patch.object(user_manager, "is_admin", return_value=True), \
         patch.object(user_manager, "update_shadow_mute", new=AsyncMock()), \
         patch.object(user_manager, "log_global_event", mock_log), \
         patch.dict(user_manager.board_data, {"b": {"shadow_mutes": {}}}, clear=False), \
         patch.dict(user_manager.BOARD_CONFIG, {"b": {"name": "Бред"}}, clear=False):
        await user_manager.cmd_shadowmute(sm_msg, board_id="b", stream="ru")

    assert sm_msg.answer.called
    sm_reply = sm_msg.answer.call_args.args[0]
    assert str(offender_id) not in sm_reply
    assert get_anon_id(offender_id, stream="ru") in sm_reply
    log_entry = mock_log.call_args.args[1]
    assert str(mod_id) not in log_entry
    assert str(offender_id) not in log_entry


@pytest.mark.asyncio
async def test_stats_generator_cross_board_scoping_and_isolation(isolated_test_db):
    """fetch_user_stats_data must scope stats to target board and redact isolated users."""
    import stats_generator

    db = isolated_test_db
    uid = 445566
    other_uid = 445577
    now_ts = int(time.time())

    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('a', 'Аниме', 'Anime')"
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, role, created_at, is_isolated) VALUES (?, 'b', 100.0, 'user', ?, 0)",
        (uid, now_ts),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, role, created_at, is_isolated) VALUES (?, 'a', 9000.0, 'mod', ?, 0)",
        (uid, now_ts),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (1, 'b', ?, ?, '{\"text\": \"on b\"}', 0)",
        (uid, now_ts),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (2, 'a', ?, ?, '{\"text\": \"secret on a\"}', 0)",
        (uid, now_ts),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (3, 'a', ?, ?, '{\"text\": \"shadow\"}', 1)",
        (uid, now_ts),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, role, created_at, is_isolated) VALUES (?, 'b', 500.0, 'user', ?, 1)",
        (other_uid, now_ts),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (4, 'b', ?, ?, '{\"text\": \"isolated post\"}', 0)",
        (other_uid, now_ts),
    )
    await db.commit()

    # Non-isolated user on /b/: must NOT see /a/'s balance (9000) or /a/'s posts or fav_board='a'
    res_b = stats_generator.fetch_user_stats_data(uid, "b")
    assert res_b["balance"] == 100.0
    assert res_b["posts_count"] == 1
    assert res_b["fav_board"] == "b"

    # Isolated user: completely redacted
    res_iso = stats_generator.fetch_user_stats_data(other_uid, "b")
    assert res_iso.get("is_isolated") is True
    assert res_iso["balance"] == 0.0
    assert res_iso["posts_count"] == 0


@pytest.mark.asyncio
async def test_stats_hub_wrapped_filename_and_global_top_privacy(isolated_test_db):
    """stats_hub_router hides user_id in PNG filenames; cmd_global_top hides isolated users & shadow posts."""
    import io
    import stats_hub_router
    import user_manager

    uid = 61080301
    iso_uid = 61080302
    db = isolated_test_db
    now_ts = int(time.time())

    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 300.0, 0)", (uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 99999.0, 1)", (iso_uid,))
    await db.execute("INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (10, 'b', ?, ?, '{}', 0)", (uid, now_ts))
    await db.execute("INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (11, 'b', ?, ?, '{}', 0)", (iso_uid, now_ts))
    await db.commit()

    # 1. stats_hub_router filename
    msg = make_mock_message(user_id=uid, text="/my_wrapped")
    status_mock = MagicMock()
    status_mock.delete = AsyncMock()
    msg.reply = AsyncMock(return_value=status_mock)
    msg.reply_photo = AsyncMock()
    with patch.object(stats_hub_router.my_wrapped_generator, "generate_my_wrapped_poster", return_value=io.BytesIO(b"PNG")):
        await stats_hub_router.cmd_my_wrapped(msg)
    sent_photo = msg.reply_photo.call_args.kwargs["photo"]
    assert str(uid) not in sent_photo.filename
    assert get_anon_id(uid) in sent_photo.filename

    # 2. cmd_global_top excludes isolated users
    top_msg = make_mock_message(user_id=uid, text="/global_top")
    wait_mock = MagicMock()
    wait_mock.delete = AsyncMock()
    top_answers = []

    async def capture_ans(text, **kwargs):
        top_answers.append(text)
        return wait_mock

    top_msg.answer = AsyncMock(side_effect=capture_ans)
    await user_manager.cmd_global_top(top_msg, board_id="b", stream="ru")
    leaderboard_html = top_answers[-1]
    assert generate_anon_name(uid) in leaderboard_html
    assert generate_anon_name(iso_uid) not in leaderboard_html


def test_deanonymizer_no_double_html_escape():
    """deanonymizer templates must not double-escape HTML entities or concatenate list items."""
    import deanonymizer

    for _ in range(40):
        out = deanonymizer.generate_deanon_info(lang="ru")
        assert "&amp;quot;" not in out
        assert "</b><b>" not in out
