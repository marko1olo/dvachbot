# -*- coding: utf-8 -*-
"""Wave 17 Track 1 tests: tokenless CB guard, banner disk fallback, media_group blocked guard,
persist_uploaded_single_file_id cooldown, witching_hour strict token matching, and
safe_begin_immediate sticky interrupted auto-recycle.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import SendMediaGroup, SendMessage

import broadcaster
import common.board_config as board_config
import common.db_pool as db_pool_mod
import shared_state
import witching_hour

MSK = timezone(timedelta(hours=3))


def _make_broadcaster(board_id: str, bot_instance, content: dict, recipients=None) -> broadcaster.MessageBroadcaster:
    shared_state.board_data[board_id] = {
        "users": {"active": set(recipients or {1, 2, 3, 4, 5}), "banned": set()},
        "user_settings": {},
        "user_state": {},
    }
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot_instance,
        board_id=board_id,
        recipients=set(recipients or {1}),
        content=content,
    )
    mb = broadcaster.MessageBroadcaster(cfg)
    mb.users_settings = {}
    return mb


@pytest.mark.asyncio
async def test_remove_blocked_users_aborts_when_board_has_no_dedicated_token(monkeypatch):
    """Foreign /b/ bot must NEVER purge subscribers of a tokenless board like /biz/."""
    fake_cfg = {
        "b": {"token": "b_tok_123"},
        "biz": {"token": None},
    }
    b_bot = MagicMock()
    b_bot.token = "b_tok_123"
    mb = _make_broadcaster("biz", b_bot, {"type": "text", "text": "ghost"}, recipients={10, 20, 30})
    mb.blocked_users = {10, 20}

    with patch.dict(board_config.BOARD_CONFIG, fake_cfg, clear=False), \
         patch("common.database.deactivate_users_from_board_batch", new_callable=AsyncMock) as mock_del:
        await mb._remove_blocked_users()

    mock_del.assert_not_awaited()
    assert shared_state.board_data["biz"]["users"]["active"] == {1, 2, 3, 4, 5} or {10, 20, 30}.issubset(
        shared_state.board_data["biz"]["users"]["active"]
    )


@pytest.mark.asyncio
async def test_remove_blocked_users_aborts_on_tokenless_bot_or_mismatch():
    fake_cfg = {"biz": {"token": "biz_tok_real"}, "b": {"token": "b_tok_real"}}
    for tok in (None, "", "   ", "b_tok_real"):
        bot = MagicMock()
        bot.token = tok
        mb = _make_broadcaster("biz", bot, {"type": "text", "text": "hi"}, recipients={1, 2, 3})
        mb.blocked_users = {1}
        with patch.dict(board_config.BOARD_CONFIG, fake_cfg, clear=False), \
             patch("common.database.deactivate_users_from_board_batch", new_callable=AsyncMock) as mock_del:
            await mb._remove_blocked_users()
        mock_del.assert_not_awaited()
        assert 1 in shared_state.board_data["biz"]["users"]["active"]


@pytest.mark.asyncio
async def test_banner_filename_disk_fallback_and_path_traversal_guard(tmp_path):
    """Recovers photo bytes from BANNERS_DIR when file_id is None & image_bytes is placeholder."""
    import banner_manager

    banner_file = tmp_path / "test_banner_w17.jpg"
    banner_bytes = b"\xff\xd8\xff\xe0" + b"\x42" * 64
    banner_file.write_bytes(banner_bytes)

    bot = MagicMock()
    bot.token = "b_tok"
    sent_msg = MagicMock(message_id=777, photo=[MagicMock(file_id="healed_fid_1")])
    bot.send_photo = AsyncMock(return_value=sent_msg)
    bot.send_message = AsyncMock()

    content = {
        "type": "photo",
        "post_num": 636567,
        "file_id": None,
        "image_bytes": "<бинарные данные: 5072566 байт>",
        "banner_filename": "test_banner_w17.jpg",
        "caption": "Banner post",
        "header": "Пост №636567",
    }
    mb = _make_broadcaster("b", bot, content, recipients={42})
    mb._record_healed_file_id = AsyncMock()

    with patch.object(banner_manager, "BANNERS_DIR", tmp_path):
        res = await mb._send_one(42, telegram_request_timeout_sec=10)

    assert res is not None
    bot.send_photo.assert_awaited_once()
    sent_photo = bot.send_photo.call_args.kwargs["photo"]
    assert getattr(sent_photo, "data", None) == banner_bytes
    bot.send_message.assert_not_awaited()

    # Path traversal attempt must NOT read outside BANNERS_DIR
    outside_dir = tmp_path / "sub"
    outside_dir.mkdir()
    secret = tmp_path / "secret.jpg"
    secret.write_bytes(b"SECRET")
    bot.send_photo.reset_mock()
    bot.send_message.reset_mock()
    bad_content = {
        "type": "photo",
        "post_num": 636568,
        "file_id": None,
        "banner_filename": "../secret.jpg",
        "caption": "Traversal attempt",
    }
    mb_bad = _make_broadcaster("b", bot, bad_content, recipients={42})
    with patch.object(banner_manager, "BANNERS_DIR", outside_dir):
        await mb_bad._send_one(42, telegram_request_timeout_sec=10)
    bot.send_photo.assert_not_awaited()
    bot.send_message.assert_awaited_once()  # fell back to text cleanly


@pytest.mark.asyncio
async def test_media_group_blocked_bad_request_raises_forbidden_not_text_fallback():
    """Single dead/blocked user returning 'chat not found' must raise Forbidden, never downgrade album."""
    bot = MagicMock()
    bot.token = "b_tok"
    bot.send_media_group = AsyncMock(
        side_effect=TelegramBadRequest(
            method=SendMediaGroup(chat_id=99, media=[]),
            message="Bad Request: chat not found",
        )
    )
    bot.send_photo = AsyncMock()
    bot.send_message = AsyncMock()

    content = {
        "type": "media_group",
        "post_num": 642450,
        "caption": "Album",
        "media": [
            {"type": "photo", "file_id": "fid_1"},
            {"type": "photo", "file_id": "fid_2"},
        ],
    }
    mb = _make_broadcaster("b", bot, content, recipients={99})
    with pytest.raises(TelegramForbiddenError):
        await mb._send_one(99, telegram_request_timeout_sec=10)

    assert 99 in mb.blocked_users
    assert mb.media_group_fallback_to_text is False
    bot.send_photo.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_group_single_item_blocked_bad_request_raises_forbidden():
    """1-item media_group routed via send_media_group must also treat blocked BadRequest as Forbidden."""
    bot = MagicMock()
    bot.token = "b_tok"
    bot.send_photo = MagicMock()  # non-coroutine triggers use_single=False -> send_media_group
    bot.send_media_group = AsyncMock(
        side_effect=TelegramBadRequest(
            method=SendMediaGroup(chat_id=99, media=[]),
            message="Bad Request: bot_to_bot",
        )
    )
    bot.send_message = AsyncMock()

    content = {
        "type": "media_group",
        "post_num": 643269,
        "caption": "One-item album",
        "media": [{"type": "photo", "file_id": "fid_only"}],
    }
    mb = _make_broadcaster("b", bot, content, recipients={99})
    with pytest.raises(TelegramForbiddenError):
        await mb._send_one(99, telegram_request_timeout_sec=10)

    assert 99 in mb.blocked_users
    assert mb.media_group_fallback_to_text is False
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_uploaded_single_file_id_applies_cooldown_after_db_error(isolated_test_db):
    """Transient SQLite failure must trigger a 30s per-post cooldown (no 500x retry storm)."""
    await isolated_test_db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', 0, ?, ?)",
        (639154, '{"type":"voice"}', 1798700000.0),
    )
    await isolated_test_db.commit()

    bot = MagicMock()
    bot.token = "b_tok"
    mb = _make_broadcaster("b", bot, {"type": "voice", "post_num": 639154}, recipients={1})
    mb._persist_file_id_cooldown_sec = 30.0

    mock_get_pool = AsyncMock(side_effect=sqlite3.OperationalError("interrupted"))
    with patch("common.db_pool.get_pool", mock_get_pool):
        await mb._persist_uploaded_voice_file_id("voice_fid_1")
        await mb._persist_uploaded_voice_file_id("voice_fid_1")
        await mb._persist_uploaded_voice_file_id("voice_fid_1")

    assert mock_get_pool.await_count == 1
    assert "voice_fid_1" not in mb._persisted_file_ids

    # Expire cooldown -> retry succeeds against isolated_test_db and clears cooldown entry
    mb._persist_file_id_retry_after[(639154, "voice")] = time.monotonic() - 1.0
    ok_pool = AsyncMock(return_value=isolated_test_db)
    with patch("common.db_pool.get_pool", ok_pool):
        await mb._persist_uploaded_voice_file_id("voice_fid_1")

    assert ok_pool.await_count == 1
    assert "voice_fid_1" in mb._persisted_file_ids
    assert (639154, "voice") not in mb._persist_file_id_retry_after


@pytest.mark.asyncio
async def test_witching_hour_strictly_matches_board_tokens_single_and_dict():
    night_ts = datetime(2026, 11, 15, 2, 30, 0, tzinfo=MSK).timestamp()
    fake_cfg = {
        "b": {"token": "tok_b"},
        "sex": {"token": "tok_sex"},
        "biz": {"token": None},
    }
    bot_b = SimpleNamespace(token="tok_b")
    bot_sex = SimpleNamespace(token="tok_sex")

    send_mock = AsyncMock()
    fake_main = SimpleNamespace(
        board_data={
            "biz": {"users": {"active": {10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20}, "banned": set()}},
            "b": {"users": {"active": {101}, "banned": set()}},
            "sex": {"users": {"active": {202}, "banned": set()}},
        },
        state={"post_counter": 10},
        format_header=AsyncMock(return_value="HDR"),
        send_message_to_users=send_mock,
        BroadcastConfig=shared_state.BroadcastConfig,
        get_board_chunk=AsyncMock(return_value="ctx"),
    )

    old_any = witching_hour._last_any_ghost_ts
    witching_hour._last_ghost_post_ts.clear()
    witching_hour._last_any_ghost_ts = 0.0
    try:
        # 1. Single /b/ bot -> MUST ONLY target 'b' (never tokenless 'biz' or foreign 'sex')
        with patch.dict(board_config.BOARD_CONFIG, fake_cfg, clear=False), \
             patch("witching_hour.time.time", return_value=night_ts), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value="boo"), \
             patch("common.database.create_post", new_callable=AsyncMock, return_value=111):
            ok = await witching_hour._run_ghost_tick(bot_b, _main=fake_main)
        assert ok is True
        cfg1 = send_mock.call_args.args[0]
        assert cfg1.board_id == "b"
        assert cfg1.bot_instance is bot_b

        # 2. Dict of bots after 'b' cooldown -> skips tokenless 'biz', selects 'sex' with bot_sex
        send_mock.reset_mock()
        with patch.dict(board_config.BOARD_CONFIG, fake_cfg, clear=False), \
             patch("witching_hour.time.time", return_value=night_ts + 421.0), \
             patch("witching_hour.is_witching_hour_active", return_value=True), \
             patch("witching_hour.random.random", return_value=0.01), \
             patch("summarize.summarize_text_with_hf", new_callable=AsyncMock, return_value="boo2"), \
             patch("common.database.create_post", new_callable=AsyncMock, return_value=112):
            ok2 = await witching_hour._run_ghost_tick({"b": bot_b, "sex": bot_sex}, _main=fake_main)
        assert ok2 is True
        cfg2 = send_mock.call_args.args[0]
        assert cfg2.board_id == "sex"
        assert cfg2.bot_instance is bot_sex
    finally:
        witching_hour._last_ghost_post_ts.clear()
        witching_hour._last_any_ghost_ts = old_any


@pytest.mark.asyncio
async def test_safe_begin_immediate_recycles_sticky_interrupted_connection(tmp_path):
    """safe_begin_immediate must self-heal when shared _db_connection is stuck in 'interrupted'."""
    db_file = str(tmp_path / "safe_begin_intr.db")
    orig_conn = db_pool_mod._db_connection
    orig_db_name = db_pool_mod.DB_NAME
    try:
        db_pool_mod.DB_NAME = db_file
        db_pool_mod._db_connection = None
        old_conn = await db_pool_mod.get_pool()
        await old_conn.execute("CREATE TABLE s (id INTEGER PRIMARY KEY, v TEXT);")
        await old_conn.executemany("INSERT INTO s (v) VALUES (?)", [(f"r{i}",) for i in range(5)])

        abandoned_cur = await old_conn.execute("SELECT v FROM s")
        await abandoned_cur.fetchone()
        old_conn._conn.interrupt()

        # Verify sticky 'interrupted' state directly (matches test_db_delivery_wal_fixes.py)
        with pytest.raises(Exception, match="interrupted"):
            await old_conn.execute("ROLLBACK")

        started = await db_pool_mod.safe_begin_immediate(old_conn)
        assert started is True
        healed_conn = await db_pool_mod.get_pool()
        assert healed_conn is not old_conn
        await healed_conn.execute("INSERT INTO s (v) VALUES ('b');")
        await db_pool_mod.safe_commit(healed_conn, started_by_caller=started)

        async with healed_conn.execute("SELECT COUNT(*) FROM s") as c:
            assert (await c.fetchone())[0] == 6
        del abandoned_cur
    finally:
        if db_pool_mod._db_connection is not None:
            await db_pool_mod.close_pool()
        db_pool_mod._db_connection = orig_conn
        db_pool_mod.DB_NAME = orig_db_name
