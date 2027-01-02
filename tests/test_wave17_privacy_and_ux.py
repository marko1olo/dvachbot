# -*- coding: utf-8 -*-
"""
tests/test_wave17_privacy_and_ux.py — Wave 17 Track 2 Regression Tests.

Covers:
1. criminal_syndicate_engine.execute_pickpocket masks victim_tag as 'Анон'/'Анона'
   whenever target is_isolated=1 across beginner_protected & isolated refusals,
   and uses canonical get_isolated_user_ids safely even on minimal schemas.
2. votemute_engine.compute_dynamic_quorum docstring matches live max(3, min(6, ceil(active_1h * 0.35)))
   and cmd_votemute usage explains >=5 posts/7d + online-scaling quorum.
3. bot_helpers.get_help_hub_keyboard('boards') hides tgach.top URL when SITE_ONLINE=False
   and keeps it when SITE_ONLINE=True across RU/EN/JP.
4. admin_manager.cmd_token emits HTML <b> (no Markdown **) + offline maintenance note when SITE_ONLINE=False.
5. ai_manager.maybe_send_persona_dm_hints amulet_upsell DM includes '/slop hide' opt-out hint.
6. help_text RU/EN/JP list /dopros with reply + 30m cooldown in both actions & crime sections.
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import admin_manager
import ai_manager
import bot_helpers
import common.config as common_config
import criminal_syndicate_engine as cse
import help_text
import votemute_engine
from common.anon_identity import get_anon_id


@pytest.mark.asyncio
async def test_pickpocket_masks_isolated_victim_tag(isolated_test_db):
    db = isolated_test_db
    thief = 51001
    victim_iso = 51002
    victim_iso_newbie = 51003
    iso_tag = get_anon_id(victim_iso)
    newbie_tag = get_anon_id(victim_iso_newbie)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, active_items) VALUES (?, 'b', ?)",
        (thief, json.dumps({"lockpick": 3})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'b', 10000, 50, 1)",
        (victim_iso,),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'b', 10000, 5, 1)",
        (victim_iso_newbie,),
    )
    await db.commit()

    ok1, msg1, meta1 = await cse.execute_pickpocket(db, thief, victim_iso, "b")
    assert ok1 is False and meta1.get("isolated") is True
    assert iso_tag not in msg1
    assert "самоизоляц" not in msg1.lower() or "цель в самоизоляции" in msg1.lower()
    assert "Анон" in msg1

    ok2, msg2, meta2 = await cse.execute_pickpocket(db, thief, victim_iso_newbie, "b")
    assert ok2 is False and meta2.get("beginner_protected") is True
    assert newbie_tag not in msg2
    assert "Анона" in msg2


@pytest.mark.asyncio
async def test_votemute_docstring_and_usage_copy():
    assert "max(3, min(6, ceil(active_1h * 0.35)))" in (votemute_engine.compute_dynamic_quorum.__doc__ or "")
    msg = MagicMock()
    msg.from_user.id = 52001
    msg.reply_to_message = None
    msg.text = "/votemute"
    msg.answer = AsyncMock()

    await votemute_engine.cmd_votemute(msg, board_id="b")
    usage = msg.answer.call_args.args[0]
    assert "5 постами за 7 дней" in usage
    assert "кворум растёт с онлайном" in usage


def test_bot_helpers_boards_keyboard_gates_site_online():
    def _urls(kb):
        return [b.url for row in kb.inline_keyboard for b in row if getattr(b, "url", None)]

    with patch.object(common_config, "SITE_ONLINE", False), \
         patch.object(bot_helpers, "ENABLE_MULTILANG", True):
        for lang in ("ru", "en", "jp"):
            kb = bot_helpers.get_help_keyboard("boards", "b", stream=lang)
            assert not any("tgach.top" in u for u in _urls(kb))

    with patch.object(common_config, "SITE_ONLINE", True), \
         patch.object(bot_helpers, "ENABLE_MULTILANG", True):
        for lang in ("ru", "en", "jp"):
            kb = bot_helpers.get_help_keyboard("boards", "b", stream=lang)
            assert any("tgach.top" in u for u in _urls(kb))


@pytest.mark.asyncio
async def test_admin_manager_cmd_token_html_and_offline_note():
    for lang, expected in (("ru", "техобслуживании"), ("en", "maintenance"), ("jp", "メンテナンス")):
        msg = MagicMock()
        msg.from_user.id = 53001
        msg.answer = AsyncMock()
        msg.delete = AsyncMock()
        with patch.object(common_config, "SITE_ONLINE", False), \
             patch.object(admin_manager, "ENABLE_MULTILANG", True), \
             patch.object(admin_manager, "get_or_create_api_token", AsyncMock(return_value="ABC123")):
            await admin_manager.cmd_token(msg, board_id="b", stream=lang)
        txt = msg.answer.call_args_list[0].args[0]
        assert "**" not in txt
        assert "<b>" in txt
        assert expected in txt


@pytest.mark.asyncio
async def test_amulet_upsell_dm_mentions_slop_hide():
    ai_manager._LAST_PERSONA_CALL_HINT_TS.clear()
    ai_manager._LAST_AMULET_UPSELL_HINT_TS.clear()
    bot = AsyncMock()

    sent = await ai_manager.maybe_send_persona_dm_hints(
        bot, 54001, "b", persona_id="cyberchad", persona_title="Киберчед",
        has_amulet=False, is_roast=True, now=1_767_225_600.0,
    )
    assert sent == ["amulet_upsell"]
    dm_text = bot.send_message.call_args.args[1]
    assert "/slop hide" in dm_text


def test_help_text_lists_dopros_with_cooldown_in_all_langs():
    for lang in ("ru", "en", "jp"):
        actions_page = help_text.get_help_hub_page("actions", lang=lang)
        crime_page = help_text.get_help_hub_page("crime", lang=lang)
        assert "/dopros" in actions_page
        assert "/dopros" in crime_page
        assert "30" in actions_page
        assert "30" in crime_page
