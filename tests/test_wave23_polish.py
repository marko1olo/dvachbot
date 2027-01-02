# -*- coding: utf-8 -*-
"""Wave 23 polish tests: deactivated admin caching, snitch:pardon debounce, work card 'not modified' silence."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

import admin_manager
import economy_extension
import extreme_defense_engine as ede


@pytest.mark.asyncio
async def test_deactivated_admin_cached_after_first_permanent_error(caplog):
    dead_admin = 7716348189
    live_admin = 100001
    bot = AsyncMock()

    async def fake_send(chat_id, *args, **kwargs):
        if chat_id == dead_admin:
            raise RuntimeError("Telegram server says - Forbidden: user is deactivated")
        return True

    bot.send_message = AsyncMock(side_effect=fake_send)
    bot.send_photo = AsyncMock(side_effect=fake_send)
    ede._DISABLED_ALERT_ADMINS.discard(dead_admin)
    ede._DISABLED_ALERT_ADMINS.discard(live_admin)

    try:
        with caplog.at_level(logging.WARNING, logger="extreme_defense"), \
             patch("extreme_defense_engine.get_all_admin_ids", return_value={dead_admin, live_admin}):
            c1 = await ede.send_auto_snitch_alert(bot, user_id=55, board_id="b", post_num=10, reason="r1")
            c2 = await ede.send_auto_snitch_alert(bot, user_id=55, board_id="b", post_num=11, reason="r2")
            c3 = await ede.send_safety_review_to_admins(
                bot, image_bytes=b"x" * 100, file_id="fid_1", reason="r3", post_num=12, author_id=55, board_id="b"
            )
        assert (c1, c2, c3) == (1, 1, 1)
        assert dead_admin in ede._DISABLED_ALERT_ADMINS
        dead_calls = [c for c in bot.send_message.call_args_list if c.args and c.args[0] == dead_admin]
        dead_photo_calls = [c for c in bot.send_photo.call_args_list if c.args and c.args[0] == dead_admin]
        # Tried dead admin once, then suppressed across both send_auto_snitch_alert and send_safety_review_to_admins
        assert len(dead_calls) == 1
        assert len(dead_photo_calls) == 0
        assert "permanently unreachable" in caplog.text
    finally:
        ede._DISABLED_ALERT_ADMINS.discard(dead_admin)
        ede._DISABLED_ALERT_ADMINS.discard(live_admin)


@pytest.mark.asyncio
async def test_snitch_pardon_debounces_repeated_clicks_and_clears_markup(isolated_test_db):
    admin_id = 910001
    target_id = 920002
    post_num = 644001
    if hasattr(admin_manager.handle_snitch_callback, "_pardon_debounce"):
        admin_manager.handle_snitch_callback._pardon_debounce.clear()

    def make_cb():
        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=admin_id, username="modtest")
        cb.data = f"snitch:pardon:{target_id}:b:{post_num}"
        cb.message = MagicMock()
        cb.message.html_text = "Alert"
        cb.message.text = "Alert"
        cb.message.caption = None
        cb.message.photo = None
        cb.message.edit_text = AsyncMock()
        cb.message.edit_reply_markup = AsyncMock()
        cb.answer = AsyncMock()
        return cb

    mock_log = AsyncMock()
    with patch("bot_helpers.is_admin", return_value=True), \
         patch.object(admin_manager, "log_global_event", mock_log), \
         patch("common.database.remove_global_mute", AsyncMock()), \
         patch("common.database.add_or_activate_user", AsyncMock()), \
         patch("extreme_defense_engine.clear_user_extreme_strikes", AsyncMock()), \
         patch("votemute_engine.lift_unbribable_folk_mute", AsyncMock()), \
         patch("admin_manager.safe_callback_answer", AsyncMock()) as mock_ans:
        cb1 = make_cb()
        cb2 = make_cb()
        await admin_manager.handle_snitch_callback(cb1)
        await admin_manager.handle_snitch_callback(cb2)

    assert mock_log.await_count == 1
    assert any("Уже оправдан" in str(c.args) for c in mock_ans.call_args_list)
    if hasattr(admin_manager.handle_snitch_callback, "_pardon_debounce"):
        admin_manager.handle_snitch_callback._pardon_debounce.clear()


@pytest.mark.asyncio
async def test_cb_work_action_ignores_message_not_modified_warning(isolated_test_db, caplog):
    await isolated_test_db.execute(
        "INSERT OR IGNORE INTO Users (user_id, board_id, role, balance, active_items) VALUES (?, 'b', 'user', 100, '{}')",
        (930001,),
    )
    await isolated_test_db.commit()

    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=930001)
    cb.data = "work_act:test"
    cb.message = MagicMock()
    cb.message.photo = None
    cb.message.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(
            method=MagicMock(),
            message="Bad Request: message is not modified: specified new message content and reply markup are exactly the same",
        )
    )
    cb.answer = AsyncMock()

    with caplog.at_level(logging.WARNING, logger="economy_extension"), \
         patch.object(economy_extension, "get_pool", AsyncMock(return_value=isolated_test_db)), \
         patch("main._build_work_card", AsyncMock(return_value=("card", None))):
        await economy_extension.cb_work_action(cb, board_id="b")

    cb.message.edit_text.assert_awaited_once()
    assert "Work card refresh failed" not in caplog.text
