# -*- coding: utf-8 -*-
"""Regression tests for moderation toggle persistence, RAM-purge preservation,
anonymity/isolation guards, NY 2027 wiring, megaphone key alias, and dead-admin cache.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError

from common.database import update_user_settings_db
from handlers import message_router as mr
import main


def _make_message(
    user_id: int = 111222,
    text: str = "",
    chat_id: int = -100999,
    content_type: str = "text",
    reply_from_id: int | None = None,
    reply_is_bot: bool = False,
    reply_msg_id: int = 500,
    document=None,
):
    msg = MagicMock()
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.from_user.is_bot = False
    msg.chat = MagicMock()
    msg.chat.id = chat_id
    msg.chat.type = "private"
    msg.text = text
    msg.caption = None
    msg.html_text = text
    msg.content_type = content_type
    msg.document = document
    msg.media_group_id = None
    msg.date = datetime.now(timezone.utc)
    msg.answer = AsyncMock()
    msg.reply = AsyncMock()
    msg.delete = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.id = 999999999
    msg.bot.send_message = AsyncMock()
    if reply_from_id is not None:
        rep = MagicMock()
        rep.message_id = reply_msg_id
        rep.from_user = MagicMock()
        rep.from_user.id = reply_from_id
        rep.from_user.is_bot = reply_is_bot
        msg.reply_to_message = rep
    else:
        msg.reply_to_message = None
    return msg


def test_purge_users_from_board_ram_preserves_moderation_settings():
    b_data = {
        "last_activity": {10: 1.0, 20: 1.0},
        "user_settings": {
            10: {"nsfw": True, "hide": set(), "shadow_gif": False, "shadow_sticker": False, "shadow_media": False, "lie_media": False, "is_isolated": False},
            20: {"nsfw": False, "hide": set(), "shadow_gif": True},
            30: {"nsfw": False, "hide": set(), "shadow_sticker": True},
            40: {"nsfw": False, "hide": set(), "shadow_media": True},
            50: {"nsfw": False, "hide": set(), "lie_media": True},
            60: {"nsfw": False, "hide": set(), "is_isolated": True},
        },
    }
    main._purge_users_from_board_ram_unlocked(b_data, [10, 20, 30, 40, 50, 60])
    assert 10 not in b_data["last_activity"]
    assert 10 not in b_data["user_settings"]
    for preserved_uid in (20, 30, 40, 50, 60):
        assert preserved_uid in b_data["user_settings"], f"Expected {preserved_uid} preserved"


@pytest.mark.asyncio
async def test_ensure_and_lazy_load_user_settings_preserve_and_load_db(isolated_test_db):
    uid = 700101
    await isolated_test_db.execute(
        "INSERT INTO Users (user_id, board_id, status, shadow_ban_gif, shadow_ban_sticker, shadow_ban_media, lie_media, is_isolated) "
        "VALUES (?, 'b', 'active', 1, 0, 1, 1, 1)",
        (uid,),
    )
    await isolated_test_db.commit()

    b_data = {"user_settings": {}}
    loaded = await mr._load_user_settings_from_db_if_missing(b_data, uid, "b")
    assert loaded["shadow_gif"] is True
    assert loaded["shadow_sticker"] is False
    assert loaded["shadow_media"] is True
    assert loaded["lie_media"] is True
    assert loaded["is_isolated"] is True

    # Calling _ensure_user_settings_entry must never clobber existing flags
    ensured = mr._ensure_user_settings_entry(b_data, uid)
    assert ensured["shadow_gif"] is True
    assert ensured["shadow_media"] is True
    assert ensured["lie_media"] is True
    assert ensured["is_isolated"] is True


@pytest.mark.asyncio
async def test_document_gif_blocked_by_shadow_gif(isolated_test_db):
    uid = 700202
    await isolated_test_db.execute(
        "INSERT INTO Users (user_id, board_id, status, shadow_ban_gif) VALUES (?, 'b', 'active', 1)",
        (uid,),
    )
    await isolated_test_db.commit()

    gif_doc_mime = MagicMock(mime_type="image/gif", file_name="clip.dat")
    gif_doc_ext = MagicMock(mime_type="application/octet-stream", file_name="ANIM.GIF")
    pdf_doc = MagicMock(mime_type="application/pdf", file_name="doc.pdf")

    msg_mime = _make_message(user_id=uid, content_type="document", document=gif_doc_mime)
    msg_ext = _make_message(user_id=uid, content_type="document", document=gif_doc_ext)
    msg_pdf = _make_message(user_id=uid, content_type="document", document=pdf_doc)

    with patch.dict(mr.board_data, {"b": {"users": {"active": {uid}, "banned": set()}, "shadow_mutes": {}, "user_settings": {}}}, clear=False), \
         patch.object(mr, "is_admin", return_value=False), \
         patch.object(mr, "is_user_in_memory_shadow_muted", return_value=False), \
         patch("common.database.get_shadow_mute_info", AsyncMock(return_value={"is_muted": False})):
        assert await mr._is_user_shadow_muted_early(uid, "b", msg_mime) is True
        assert await mr._is_user_shadow_muted_early(uid, "b", msg_ext) is True
        assert await mr._is_user_shadow_muted_early(uid, "b", msg_pdf) is False


@pytest.mark.asyncio
async def test_global_media_toggles_persist_and_sync_all_boards(isolated_test_db):
    uid = 700303
    await isolated_test_db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('po', 'Политика')"
    )
    for b_id in ("b", "po"):
        await isolated_test_db.execute(
            "INSERT INTO Users (user_id, board_id, status) VALUES (?, ?, 'active')",
            (uid, b_id),
        )
    await isolated_test_db.commit()

    anon_tag = main.get_anon_id(uid)
    fake_boards = {
        "b": {"user_settings": {}},
        "po": {"user_settings": {}},
    }
    msg = _make_message(user_id=1, text=f"/togglemedia [{anon_tag}]")

    with patch.dict(main.board_data, fake_boards, clear=False), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "log_global_event", AsyncMock()):
        await main.cmd_toggle_media(msg, "b", "ru")

    assert fake_boards["b"]["user_settings"][uid]["shadow_media"] is True
    assert fake_boards["po"]["user_settings"][uid]["shadow_media"] is True

    async with isolated_test_db.execute(
        "SELECT board_id, shadow_ban_media FROM Users WHERE user_id = ? ORDER BY board_id",
        (uid,),
    ) as cur:
        rows = await cur.fetchall()
    assert rows == [("b", 1), ("po", 1)]

    # Verify /togglestickers accepts anon tag and persists globally
    msg_st = _make_message(user_id=1, text=f"/togglesticker {uid}")
    with patch.dict(main.board_data, fake_boards, clear=False), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "log_global_event", AsyncMock()):
        await main.cmd_toggle_stickers(msg_st, "b", "ru")
    assert fake_boards["b"]["user_settings"][uid]["shadow_sticker"] is True
    assert fake_boards["po"]["user_settings"][uid]["shadow_sticker"] is True


@pytest.mark.asyncio
async def test_admin_restrictions_board_shows_media_flags():
    uid = 700404
    fake_board = {
        "b": {
            "users": {"banned": set(), "active": {uid}},
            "mutes": {},
            "shadow_mutes": {},
            "user_settings": {
                uid: {
                    "shadow_gif": True,
                    "shadow_sticker": True,
                    "shadow_media": True,
                    "lie_media": True,
                }
            },
        }
    }
    cb = MagicMock()
    cb.data = "restrictions_b"
    cb.from_user = MagicMock(id=1)
    cb.answer = AsyncMock()
    cb.message = MagicMock(spec=main.types.Message)
    cb.message.edit_text = AsyncMock()

    with patch.dict(main.board_data, fake_board, clear=False), \
         patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "safe_callback_answer", AsyncMock()):
        await main.admin_restrictions_board(cb, "b", "ru")

    rendered = cb.message.edit_text.call_args[0][0]
    assert "Теневой бан GIF" in rendered
    assert "Теневой бан стикеров" in rendered
    assert "Теневой бан ВСЕХ медиа" in rendered
    assert "Подмена медиа архивом" in rendered


@pytest.mark.asyncio
async def test_dopros_fine_pay_isolation_db_fallback_and_anon_masking(isolated_test_db):
    caller_id = 700501
    iso_target_id = 700502
    normal_target_id = 700503

    await isolated_test_db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('po', 'Политика')"
    )
    await isolated_test_db.execute(
        "INSERT INTO Users (user_id, board_id, status, is_isolated, balance) VALUES (?, 'b', 'active', 0, 500)",
        (caller_id,),
    )
    await isolated_test_db.execute(
        "INSERT INTO Users (user_id, board_id, status, is_isolated, balance) VALUES (?, 'po', 'active', 1, 500)",
        (iso_target_id,),
    )
    await isolated_test_db.execute(
        "INSERT INTO Users (user_id, board_id, status, is_isolated, balance) VALUES (?, 'b', 'active', 0, 500)",
        (normal_target_id,),
    )
    await isolated_test_db.commit()

    # Board 'b' RAM does NOT contain iso_target_id -> DB fallback must catch it!
    empty_ram = {"b": {"users": {"active": set(), "banned": set()}, "mutes": {}, "shadow_mutes": {}, "user_settings": {}}}
    main.USER_DOPROS_COOLDOWN.clear()
    main.ACTIVE_DOPROS.clear()
    main.USER_DRUZHINA_COOLDOWN.clear()

    msg_dopros_iso = _make_message(user_id=caller_id, reply_from_id=iso_target_id)
    with patch.dict(main.board_data, empty_ram, clear=False), \
         patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=iso_target_id)), \
         patch.object(main, "is_admin", return_value=False):
        await main.cmd_dopros(msg_dopros_iso, "b")
    assert "самоизоляции" in msg_dopros_iso.answer.call_args[0][0]

    msg_dopros_ok = _make_message(user_id=caller_id, reply_from_id=normal_target_id)
    with patch.dict(main.board_data, empty_ram, clear=False), \
         patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=normal_target_id)), \
         patch.object(main, "is_admin", return_value=False):
        await main.cmd_dopros(msg_dopros_ok, "b")
    sent_dopros = msg_dopros_ok.bot.send_message.call_args_list[0][1]["text"]
    assert main.get_anon_id(normal_target_id) not in sent_dopros
    assert "Гражданин <b>Анон</b>" in sent_dopros

    msg_pay_iso = _make_message(user_id=caller_id, text=f"/pay {iso_target_id} 50")
    with patch.dict(main.board_data, empty_ram, clear=False):
        await main.cmd_pay(msg_pay_iso, "b", "ru")
    assert "самоизоляции" in msg_pay_iso.reply.call_args[0][0]

    msg_fine_ok = _make_message(user_id=caller_id, reply_from_id=normal_target_id)
    with patch.dict(main.board_data, empty_ram, clear=False), \
         patch.object(main, "get_author_id_by_reply", AsyncMock(return_value=normal_target_id)), \
         patch.object(main, "_get_user_active_items", AsyncMock(side_effect=[
             {"badge_druzhinnik_expires": time.time() + 3600},
             {},
         ])), \
         patch.object(main, "is_admin", return_value=False):
        await main.cmd_fine(msg_fine_ok, "b")
    fine_text = msg_fine_ok.bot.send_message.call_args_list[0][1]["text"]
    assert main.get_anon_id(normal_target_id) not in fine_text
    assert "гражданина <b>Анон</b>" in fine_text


@pytest.mark.asyncio
async def test_drop_uses_plain_anon_without_double_prefix():
    uid = 700601
    amt = max(500, int(main.drop_engine.MIN_DROP_AMOUNT))
    msg = _make_message(user_id=uid, text=f"/drop {amt}")
    fake_rec = MagicMock(drop_id="d123", donor_id=uid, donor_name="Анон", amount=amt, status="active")

    with patch.object(main, "get_pool", AsyncMock(return_value=MagicMock())), \
         patch.object(main, "get_user_global_balance", AsyncMock(return_value=float(amt + 500))), \
         patch.object(main.drop_engine, "create_money_drop", AsyncMock(return_value=(True, "ok", fake_rec))) as create_mock, \
         patch("banner_manager.send_banner_message", AsyncMock(return_value=None)), \
         patch.object(main, "spawn_task", MagicMock()):
        await main.cmd_drop(msg, "b", "ru")

    assert create_mock.call_args.kwargs["donor_name"] == "Анон"


@pytest.mark.asyncio
async def test_megaphone_legacy_key_accepted_in_cmd_mega(isolated_test_db):
    uid = 700701
    await isolated_test_db.execute(
        "INSERT INTO Users (user_id, board_id, status, active_items) VALUES (?, 'b', 'active', ?)",
        (uid, json.dumps({"megaphone": True})),
    )
    await isolated_test_db.commit()

    msg = _make_message(user_id=uid, chat_id=-100777, reply_from_id=uid, reply_msg_id=42)
    fake_boards = {"b": {"active_pin": None}}

    with patch.dict(main.board_data, fake_boards, clear=False), \
         patch.dict(main.message_to_post, {(-100777, 42): 12345}, clear=False), \
         patch.object(main, "update_board_settings", AsyncMock()):
        await main.cmd_mega(msg, "b", "ru", bot=msg.bot)

    assert fake_boards["b"]["active_pin"] == 12345
    async with isolated_test_db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)
    ) as cur:
        items = json.loads((await cur.fetchone())[0])
    assert items.get("megaphone_gun") is False
    assert "megaphone" not in items


def test_dead_admin_deactivated_uses_7d_ttl():
    admin_id = 7716348189
    main._deactivated_admin_ids.pop(admin_id, None)
    exc = TelegramForbiddenError(method=MagicMock(), message="Forbidden: user is deactivated")
    now_before = time.time()
    assert main._mark_admin_dm_deactivated(admin_id, exc, "whisper_copy") is True
    assert main._is_admin_dm_deactivated(admin_id, now_ts=now_before + 2 * 86400) is True
    assert main._is_admin_dm_deactivated(admin_id, now_ts=now_before + 8 * 86400) is False
    main._deactivated_admin_ids.pop(admin_id, None)


def test_holiday_mode_unlocked_and_ny_router_before_fallback():
    assert "holiday_mode" not in main.UNFINISHED_NEW_MODES
    router_names = [r.name for r in main.dp.sub_routers]
    assert "ny_event_router" in router_names
    assert "fallback_unknown_cmd" in router_names
    assert router_names.index("ny_event_router") < router_names.index("fallback_unknown_cmd")
    assert router_names.index("fallback_unknown_cmd") < len(router_names) - 1


@pytest.mark.asyncio
async def test_cmd_daily_ny_event_x2_and_jan1_hangover(isolated_test_db, monkeypatch):
    uid = 700801
    await isolated_test_db.execute(
        "INSERT INTO Users (user_id, board_id, status, balance, active_items) VALUES (?, 'b', 'active', 0, '{}')",
        (uid,),
    )
    await isolated_test_db.commit()

    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T00:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    # 2027-01-01 10:00 MSK = 2027-01-01 07:00 UTC
    jan1_ts = int(datetime(2027, 1, 1, 7, 0, 0, tzinfo=timezone.utc).timestamp())
    msg = _make_message(user_id=uid, text="/daily")

    with patch("time.time", return_value=jan1_ts), \
         patch("banner_manager.send_banner_message", AsyncMock()) as send_mock:
        await main.cmd_daily(msg, "b", "ru")

    caption = send_mock.call_args.kwargs["caption"]
    assert "x2" in caption
    assert "на рассол" in caption
    async with isolated_test_db.execute(
        "SELECT balance, active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)
    ) as cur:
        bal, raw_ai = await cur.fetchone()
    ai = json.loads(raw_ai)
    # Day 1 reward (100 * 2) + 1000 = 1200 (or base day 1 cash * 2 + 1000)
    expected_cash = main.DAILY_STREAK_REWARDS[1]["cash"] * 2 + 1000
    assert int(bal) == expected_cash
    assert ai["pills_count"] == 1
    assert ai["pills_gun"] is True
