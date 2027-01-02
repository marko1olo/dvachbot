# -*- coding: utf-8 -*-
import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

import bot_helpers
import common.db_pool
import common.user_action_log as ual
import main
from common.anon_identity import format_admin_target_identity
from main import StackedAnimeHandler


def _capture_bg_task(tasks: list[asyncio.Task]):
    def _spawn(coro, name=None, **kwargs):
        task = asyncio.create_task(coro, name=name)
        tasks.append(task)
        return task

    return _spawn


def _make_anime_message(user_id: int, text: str) -> MagicMock:
    msg = MagicMock()
    msg.text = text
    msg.caption = None
    msg.from_user = SimpleNamespace(id=user_id)
    msg.chat = SimpleNamespace(id=user_id)
    sent = MagicMock(message_id=999)
    sent.delete = AsyncMock()
    msg.answer = AsyncMock(return_value=sent)
    msg.delete = AsyncMock()
    return msg


async def _fetch_action_rows(db, user_id: int) -> list[tuple]:
    async with db.execute(
        "SELECT user_id, board_id, action, status, target_ref, detail FROM UserActionLogs WHERE user_id = ? ORDER BY id",
        (user_id,),
    ) as cur:
        return await cur.fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cmd_text,stream,expected_cmd,expected_unit_min,expected_unit_sec",
    [
        ("/fap", "ru", "/fap", "м", "с"),
        ("/yuri 3", "en", "/yuri", "m", "s"),
        ("/hentai", "jp", "/hentai", "分", "秒"),
    ],
)
async def test_stacked_anime_muted_user_replies_logs_and_records_action(
    isolated_test_db,
    caplog,
    cmd_text,
    stream,
    expected_cmd,
    expected_unit_min,
    expected_unit_sec,
):
    uid = 7700101
    b_data = main.board_data["b"]
    prev_banned = set(b_data.setdefault("users", {"active": set(), "banned": set()}).get("banned", set()))
    prev_mutes = dict(b_data.setdefault("mutes", {}))
    b_data["users"]["banned"].discard(uid)
    b_data["mutes"][uid] = datetime.now(UTC) + timedelta(minutes=7, seconds=42)

    msg = _make_anime_message(uid, cmd_text)
    delete_calls: list[tuple[object, float]] = []
    bg_tasks: list[asyncio.Task] = []

    def fake_delete_after(sent_obj, delay):
        delete_calls.append((sent_obj, delay))
        async def _noop():
            return None
        return _noop()

    try:
        with patch.object(main, "ENABLE_MULTILANG", True), \
             patch.object(main, "delete_message_after_delay", new=fake_delete_after), \
             patch.object(main, "spawn_task", side_effect=lambda coro, **kw: coro.close()), \
             patch.object(ual, "get_pool", AsyncMock(return_value=isolated_test_db)), \
             patch.object(ual, "db_lock", common.db_pool.LazyLock()), \
             patch.object(ual, "spawn_task", side_effect=_capture_bg_task(bg_tasks)), \
             caplog.at_level(logging.WARNING):
            handler = StackedAnimeHandler(msg, "b", stream)
            await handler.process()
            if bg_tasks:
                await asyncio.gather(*bg_tasks)
    finally:
        b_data["users"]["banned"] = prev_banned
        b_data["mutes"] = prev_mutes

    msg.answer.assert_awaited_once()
    reply_text = msg.answer.await_args.args[0]
    assert "7" in reply_text
    assert expected_unit_min in reply_text and expected_unit_sec in reply_text
    assert delete_calls == [(msg.answer.return_value, 10)]
    msg.delete.assert_awaited_once()
    assert any(
        "ANIME CMD BLOCKED: muted" in rec.message and str(uid) in rec.message and "board=b" in rec.message
        for rec in caplog.records
    )

    rows = await _fetch_action_rows(isolated_test_db, uid)
    assert rows == [(uid, "b", "mute_block", "blocked", f"cmd:{expected_cmd}", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream,expected_phrase",
    [
        ("ru", "заблокированы"),
        ("en", "blocked on this board"),
        ("jp", "ブロック"),
    ],
)
async def test_stacked_anime_banned_user_replies_logs_and_records_ban_block(
    isolated_test_db,
    caplog,
    stream,
    expected_phrase,
):
    uid = 7700202
    b_data = main.board_data["b"]
    prev_banned = set(b_data.setdefault("users", {"active": set(), "banned": set()}).get("banned", set()))
    prev_mutes = dict(b_data.setdefault("mutes", {}))
    b_data["users"]["banned"].add(uid)
    b_data["mutes"].pop(uid, None)

    msg = _make_anime_message(uid, "/hentai 2")
    delete_calls: list[tuple[object, float]] = []
    bg_tasks: list[asyncio.Task] = []

    def fake_delete_after(sent_obj, delay):
        delete_calls.append((sent_obj, delay))
        async def _noop():
            return None
        return _noop()

    try:
        with patch.object(main, "ENABLE_MULTILANG", True), \
             patch.object(main, "delete_message_after_delay", new=fake_delete_after), \
             patch.object(main, "spawn_task", side_effect=lambda coro, **kw: coro.close()), \
             patch.object(ual, "get_pool", AsyncMock(return_value=isolated_test_db)), \
             patch.object(ual, "db_lock", common.db_pool.LazyLock()), \
             patch.object(ual, "spawn_task", side_effect=_capture_bg_task(bg_tasks)), \
             caplog.at_level(logging.WARNING):
            handler = StackedAnimeHandler(msg, "b", stream)
            await handler.process()
            if bg_tasks:
                await asyncio.gather(*bg_tasks)
    finally:
        b_data["users"]["banned"] = prev_banned
        b_data["mutes"] = prev_mutes

    msg.answer.assert_awaited_once()
    reply_text = msg.answer.await_args.args[0]
    assert expected_phrase in reply_text
    assert delete_calls == [(msg.answer.return_value, 10)]
    msg.delete.assert_awaited_once()
    assert any("ANIME CMD BLOCKED: banned" in rec.message for rec in caplog.records)

    rows = await _fetch_action_rows(isolated_test_db, uid)
    assert rows == [(uid, "b", "ban_block", "blocked", "cmd:/hentai", "")]


@pytest.mark.asyncio
async def test_stacked_anime_muted_reply_error_still_deletes_message(caplog):
    uid = 7700303
    b_data = main.board_data["b"]
    prev_mutes = dict(b_data.setdefault("mutes", {}))
    b_data["mutes"][uid] = datetime.now(UTC) + timedelta(minutes=3)
    msg = _make_anime_message(uid, "/fap")
    msg.answer = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="chat not found"))

    try:
        with patch.object(ual, "log_user_action_bg") as mock_log, \
             caplog.at_level(logging.WARNING):
            handler = StackedAnimeHandler(msg, "b", "ru")
            await handler.process()
    finally:
        b_data["mutes"] = prev_mutes

    mock_log.assert_called_once()
    msg.delete.assert_awaited_once()
    assert any("Failed to send anime block reply" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_stacked_anime_limits_and_cooldown_log_and_reply(caplog):
    uid = 7700404
    b_data = main.board_data["b"]
    prev_strict = set(b_data.get("anime_strict_limits", set()))
    prev_tracker = dict(b_data.get("anime_daily_tracker", {}))
    prev_hourly_cnt = main.user_hourly_image_count.get(uid, 0)
    prev_hourly_rst = main.user_hourly_image_reset.get(uid, 0.0)
    prev_last_cd = b_data.get("last_anime_cmd_time", 0)

    b_data["anime_strict_limits"] = {uid}
    b_data["anime_daily_tracker"] = {uid: {"count": 10, "reset_at": time.time() + 3600}}
    main.user_hourly_image_count[uid] = main.HOURLY_IMAGE_LIMIT
    main.user_hourly_image_reset[uid] = time.time()
    b_data["last_anime_cmd_time"] = time.time()

    try:
        with patch.object(main, "spawn_task", side_effect=lambda coro, **kw: coro.close()), \
             patch.object(ual, "log_user_action_bg") as mock_log, \
             caplog.at_level(logging.WARNING):
            msg_cd = _make_anime_message(uid, "/fap")
            assert await main.check_anime_cmd_cooldown(msg_cd, "b", lang="ru", commit=False) is False
            msg_cd.answer.assert_awaited_once()

            msg_strict = _make_anime_message(uid, "/fap")
            h_strict = StackedAnimeHandler(msg_strict, "b", "ru")
            assert await h_strict._check_strict_daily_limit(1, commit=False) is True
            msg_strict.answer.assert_awaited_once()

            msg_hourly = _make_anime_message(uid, "/fap")
            h_hourly = StackedAnimeHandler(msg_hourly, "b", "ru")
            assert await h_hourly._check_hourly_limit(1) is True
            msg_hourly.answer.assert_awaited_once()

            msg_spam = _make_anime_message(uid, "/fap")
            h_spam = StackedAnimeHandler(msg_spam, "b", "ru")
            with patch.object(main, "check_image_spam_limit", return_value=False):
                assert await h_spam._check_board_spam_limit() is True
            msg_spam.answer.assert_awaited_once()
    finally:
        b_data["anime_strict_limits"] = prev_strict
        b_data["anime_daily_tracker"] = prev_tracker
        main.user_hourly_image_count[uid] = prev_hourly_cnt
        main.user_hourly_image_reset[uid] = prev_hourly_rst
        b_data["last_anime_cmd_time"] = prev_last_cd

    actions = [(call.args[1], call.kwargs.get("target_ref")) for call in mock_log.call_args_list]
    assert actions == [
        ("anime_cooldown", "cmd"),
        ("anime_limit", "strict_daily"),
        ("anime_limit", "hourly"),
        ("anime_limit", "board_spam"),
    ]
    assert any("ANIME CMD COOLDOWN" in r.message for r in caplog.records)
    assert any("ANIME CMD LIMIT: strict_daily" in r.message for r in caplog.records)
    assert any("ANIME CMD LIMIT: hourly" in r.message for r in caplog.records)
    assert any("ANIME CMD LIMIT: board_spam" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_cmd_gshadowmute_ru_no_nameerror_and_matches_en_jp(isolated_test_db):
    admin_id = 111
    target_id = 555666
    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    msg = MagicMock()
    msg.text = f"/gshadowmute {target_id} 30m"
    msg.caption = None
    msg.reply_to_message = None
    msg.from_user = SimpleNamespace(id=admin_id)
    msg.answer = AsyncMock(return_value=status_msg)
    msg.delete = AsyncMock()

    prev_shadow = dict(main.board_data["b"].setdefault("shadow_mutes", {}))
    try:
        with patch.object(main, "ENABLE_MULTILANG", True), \
             patch.object(main, "is_admin", return_value=True), \
             patch.object(main, "BOARDS", ["b"]), \
             patch.object(main, "get_pool", AsyncMock(return_value=isolated_test_db)), \
             patch.object(main, "update_shadow_mute", AsyncMock()), \
             patch.object(main, "log_global_event", AsyncMock()):
            await main.cmd_gshadowmute(msg, board_id="b", stream="ru")
    finally:
        main.board_data["b"]["shadow_mutes"] = prev_shadow

    status_msg.edit_text.assert_awaited_once()
    edited_text = status_msg.edit_text.await_args.args[0]
    expected_ident = format_admin_target_identity(target_id, stream="ru")
    assert f"Цель: {expected_ident}\n" in edited_text
    assert "<code><code>" not in edited_text
    assert status_msg.edit_text.await_args.kwargs.get("parse_mode") == "HTML"


@pytest.mark.asyncio
async def test_missing_imports_fixed_in_main():
    assert hasattr(main, "traceback")
    assert hasattr(main, "text_assets")

    # _handle_unhandled_exception uses text_assets without NameError
    msg = MagicMock()
    msg.answer = AsyncMock()
    update = SimpleNamespace(
        message=msg,
        callback_query=None,
        model_dump_json=lambda **kw: "{}",
    )
    with patch.object(main, "_extract_update_user_and_board", return_value=(0, "b", "cmd:/test")):
        await main._handle_unhandled_exception(RuntimeError("boom"), update)
    msg.answer.assert_awaited_once()

    # _sync_save_graph_stats uses traceback.format_exc() without NameError in finally cleanup
    with patch.object(main.os, "replace", side_effect=OSError("replace failed")), \
         patch.object(main.os, "remove", side_effect=OSError("remove failed")):
        assert main._sync_save_graph_stats({"b": {}}) is False

    # admin_save_all imports git_commit_and_push_db from bot_helpers without NameError
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=1, language_code="ru")
    cb.message = MagicMock(spec=main.types.Message)
    cb.message.edit_text = AsyncMock()
    cb.message.answer = AsyncMock()
    with patch.object(main, "is_admin", return_value=True), \
         patch.object(main, "safe_callback_answer", AsyncMock()), \
         patch.object(main, "get_pool", AsyncMock(return_value=MagicMock())), \
         patch.object(common.db_pool, "run_wal_checkpoint", AsyncMock()), \
         patch.object(bot_helpers, "git_commit_and_push_db", AsyncMock(return_value=True)) as mock_push:
        await main.admin_save_all(cb)
    mock_push.assert_awaited_once()
    cb.message.edit_text.assert_awaited_once()
    assert "сохранена" in cb.message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_process_op_post_and_enter_imports_thread_notifier():
    import post_processor

    callback = MagicMock()
    callback.bot = MagicMock()
    callback.bot.send_message = AsyncMock()
    captured = []

    def fake_spawn(coro, **kw):
        captured.append(coro)
        coro.close()

    with patch.object(main, "process_new_post", AsyncMock()), \
         patch.object(main, "_get_thread_entry_keyboard", return_value=None), \
         patch.object(main, "_send_op_commands_info", AsyncMock()), \
         patch.object(main, "spawn_task", side_effect=fake_spawn), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch.object(post_processor, "post_thread_notification_to_channel", AsyncMock()) as mock_notify:
        await main._process_op_post_and_enter(
            callback=callback,
            user_id=12345,
            board_id="b",
            op_post_text="hello",
            title="Test Thread",
            thread_id="t1",
            lang="ru",
            stream="ru",
            thread_info={"title": "Test Thread"},
        )
    mock_notify.assert_called_once()
    assert len(captured) == 1
    assert os.path.exists(main.__file__)
