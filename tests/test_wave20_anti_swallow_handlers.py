# -*- coding: utf-8 -*-
"""
tests/test_wave20_anti_swallow_handlers.py — Wave 20 Track 2 Anti-Swallow & DM Isolation Tests.
"""

from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bot_helpers
import criminal_syndicate_engine as cse
import votemute_engine
from common.anon_identity import get_anon_id


def _make_cmd_msg(uid: int, text: str, reply_msg_id: int = 10) -> MagicMock:
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=uid, is_bot=False)
    msg.chat = SimpleNamespace(id=uid, type="private")
    msg.text = text
    msg.caption = None
    msg.reply_to_message = SimpleNamespace(message_id=reply_msg_id)
    msg.answer = AsyncMock()
    msg.reply = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_cmd_arrest_masks_isolated_officer_dm_and_logs_dm_error(isolated_test_db, caplog):
    db = isolated_test_db
    now = time.time()
    iso_officer = 920001
    crim = 920002
    iso_tag = get_anon_id(iso_officer)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 1000, ?, 1)",
        (iso_officer, json.dumps({"badge_druzhinnik": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 5000, ?, 0)",
        (crim, json.dumps({"wanted_stars": 1, "bounty_pool": 5000.0, "wanted_updated_at": now})),
    )
    await db.commit()

    msg = _make_cmd_msg(iso_officer, "/arrest")
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.get_pool", AsyncMock(return_value=db)), \
         patch.object(cse, "_is_criminal_caller_blocked", AsyncMock(return_value=False)), \
         patch.object(cse, "safe_resolve_target", AsyncMock(return_value=crim)):
        await cse.cmd_arrest(msg, board_id="b")

    dm_text = msg.bot.send_message.call_args.args[1]
    assert iso_tag not in dm_text
    assert "[<code>Анон</code>]" not in dm_text
    assert "Офицер Анон задержал" in dm_text

    # Now verify send failure emits WARNING instead of silent pass
    await db.execute(
        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
        (json.dumps({"wanted_stars": 1, "bounty_pool": 5000.0, "wanted_updated_at": now}), crim),
    )
    await db.commit()
    msg_err = _make_cmd_msg(iso_officer, "/arrest")
    msg_err.bot.send_message = AsyncMock(side_effect=RuntimeError("tg network boom"))
    with caplog.at_level(logging.WARNING), \
         patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.get_pool", AsyncMock(return_value=db)), \
         patch.object(cse, "_is_criminal_caller_blocked", AsyncMock(return_value=False)), \
         patch.object(cse, "safe_resolve_target", AsyncMock(return_value=crim)):
        await cse.cmd_arrest(msg_err, board_id="b")

    assert any("[cmd_arrest] Arrested user DM failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_cmd_chloroform_and_pickpocket_mask_isolated_dm_and_log_err(isolated_test_db, caplog):
    db = isolated_test_db
    iso_thief = 920010
    victim = 920011
    thief_tag = get_anon_id(iso_thief)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 5000, 50, ?, 1)",
        (iso_thief, json.dumps({"chloroform": 2, "lockpick": 2})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated) "
        "VALUES (?, 'b', 5000, 50, '{}', 0)",
        (victim,),
    )
    await db.commit()

    # Chloroform DM masks isolated thief
    msg_cl = _make_cmd_msg(iso_thief, "/chloroform")
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.get_pool", AsyncMock(return_value=db)), \
         patch.object(cse, "_is_criminal_caller_blocked", AsyncMock(return_value=False)), \
         patch.object(cse, "safe_resolve_target", AsyncMock(return_value=victim)):
        await cse.cmd_chloroform(msg_cl, board_id="b")

    cl_dm = msg_cl.bot.send_message.call_args.args[1]
    assert thief_tag not in cl_dm
    assert "[<code>Анон</code>]" not in cl_dm

    # Pickpocket caught DM masks isolated thief + logs error when send fails
    msg_pp = _make_cmd_msg(iso_thief, "/pickpocket")
    msg_pp.bot.send_message = AsyncMock(side_effect=RuntimeError("dm error"))
    with caplog.at_level(logging.WARNING), \
         patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.get_pool", AsyncMock(return_value=db)), \
         patch.object(cse, "_is_criminal_caller_blocked", AsyncMock(return_value=False)), \
         patch.object(cse, "safe_resolve_target", AsyncMock(return_value=victim)), \
         patch.object(cse.random, "random", return_value=0.99):
        await cse.cmd_pickpocket(msg_pp, board_id="b")

    pp_dm = msg_pp.bot.send_message.call_args.args[1]
    assert thief_tag not in pp_dm
    assert "[<code>Анон</code>]" not in pp_dm
    assert any("[cmd_pickpocket] Victim caught DM failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_votemute_ddl_and_mute_check_log_db_failures(caplog):
    async def _ddl_exec(sql, *args, **kwargs):
        if any(k in sql for k in ("UserImmunity", "VotemuteVoterBans", "idx_votemutes_target_status")):
            raise RuntimeError("sqlite readonly")
        return None

    bad_db = MagicMock()
    bad_db.execute = AsyncMock(side_effect=_ddl_exec)
    bad_db.commit = AsyncMock()

    with caplog.at_level(logging.WARNING):
        await votemute_engine.ensure_votemute_tables(bad_db)

    assert any("ensure UserImmunity DDL failed" in r.message for r in caplog.records)
    assert any("ensure VotemuteVoterBans DDL failed" in r.message for r in caplog.records)
    assert any("ensure Votemutes indexes failed" in r.message for r in caplog.records)

    caplog.clear()
    bad_mute_db = MagicMock()
    bad_mute_db.execute = MagicMock(side_effect=RuntimeError("db locked"))
    with caplog.at_level(logging.WARNING), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(side_effect=RuntimeError("helper boom"))):
        is_pub, is_sh = await votemute_engine._check_public_and_shadow_mute(bad_mute_db, 920020, "b")

    assert (is_pub, is_sh) == (False, False)
    assert any("DB Mutes check failed" in r.message for r in caplog.records)
    assert any("check_user_is_muted fallback failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_criminal_load_user_active_items_logs_failures(caplog):
    bad_db = MagicMock()
    bad_db.execute = MagicMock(side_effect=RuntimeError("corrupt db"))

    with caplog.at_level(logging.WARNING), \
         patch("common.bot_helpers._get_user_active_items", AsyncMock(side_effect=RuntimeError("helper fail"))):
        items = await cse.load_user_active_items(bad_db, 920030, "b")

    assert items == {}
    assert any("_get_user_active_items failed" in r.message for r in caplog.records)
    assert any("cross-board active_items fallback failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_safe_message_proxy_logs_answer_fallback(caplog):
    raw_msg = MagicMock()
    raw_msg.chat = SimpleNamespace(id=920040, type="private")
    raw_msg.from_user = SimpleNamespace(id=920040, is_bot=False)
    raw_msg.message_id = 1
    raw_msg.answer = AsyncMock(side_effect=RuntimeError("reply target gone"))
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value="sent_via_bot")
    raw_msg.bot = bot

    proxy = bot_helpers.SafeMessageProxy(raw_msg, raw_msg.from_user, bot=bot)
    with caplog.at_level(logging.WARNING):
        res = await proxy.answer("hello")

    assert res == "sent_via_bot"
    bot.send_message.assert_awaited_once()
    assert any("[FakeMessage.answer] _msg.answer failed" in r.message for r in caplog.records)
