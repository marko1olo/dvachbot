# -*- coding: utf-8 -*-
import asyncio
import importlib
import json
import logging
import os
import sqlite3
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import Message, User

import archive_manager
import broadcaster
import common.bot_helpers as bot_helpers
import delivery_manager
import shared_state
from common.board_config import parse_admins, parse_channel_id
from common.database import (
    get_thread_op_by_post_num,
    get_user_id_by_referral_code,
    register_media_repost,
    register_media_reposts_batch,
)
from common.html_utils import convert_site_tags_to_telegram
from common.referral_engine import resolve_referral_code
from common.text_utils import clean_html_for_tg
from post_processor import NewPostContext, NewPostProcessor


# ---------------------------------------------------------------------------
# 1. Mute vs laxative cursed_until separation + missing board_data key
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_regular_mute_does_not_touch_cursed_until_and_handles_missing_board(isolated_test_db):
    db = isolated_test_db
    uid = 8001001
    bid = "test_missing_board"
    future_curse = int(time.time()) + 7200

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (bid, "Missing"))
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, cursed_until) VALUES (?, ?, ?)",
        (uid, bid, future_curse),
    )

    plain_board_data = {}
    with patch.object(bot_helpers, "board_data", plain_board_data):
        await bot_helpers.apply_regular_mute(uid, bid, duration_seconds=600, reason="spam")
        assert bid in plain_board_data
        assert uid in plain_board_data[bid]["mutes"]

        async with db.execute(
            "SELECT cursed_until FROM Users WHERE user_id = ? AND board_id = ?", (uid, bid)
        ) as cur:
            row = await cur.fetchone()
        assert row is not None and int(row[0]) == future_curse

        async with db.execute(
            "SELECT expires_at FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute'",
            (uid, bid),
        ) as cur:
            mute_row = await cur.fetchone()
        assert mute_row is not None and mute_row[0] > time.time()

        await bot_helpers.remove_regular_mute(uid, bid)
        assert uid not in plain_board_data[bid]["mutes"]

        async with db.execute(
            "SELECT cursed_until FROM Users WHERE user_id = ? AND board_id = ?", (uid, bid)
        ) as cur:
            row_after = await cur.fetchone()
        assert row_after is not None and int(row_after[0]) == future_curse

        async with db.execute(
            "SELECT COUNT(*) FROM Mutes WHERE user_id = ? AND board_id = ? AND mute_type = 'mute'",
            (uid, bid),
        ) as cur:
            cnt_row = await cur.fetchone()
        assert cnt_row is not None and cnt_row[0] == 0


# ---------------------------------------------------------------------------
# 2. post_processor: ModeTransformer skip, board_keyboard retry, timeout guard, no dup process_author_results
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_flags,user_id",
    [
        ({"type": "text", "text": "sys", "is_system_message": True}, 12345),
        ({"type": "text", "text": "game", "is_game": True}, 12345),
        ({"type": "text", "text": "news", "is_newspaper": True}, 12345),
        ({"type": "text", "text": "bot"}, 0),
    ],
)
async def test_post_processor_skips_mode_transformer_for_system_posts(content_flags, user_id):
    mock_transform = AsyncMock(return_value={"type": "text", "text": "MUTATED"})
    fake_main = MagicMock(_apply_mode_transformations=mock_transform)
    ctx = NewPostContext(
        bot_instance=AsyncMock(),
        board_id="b",
        user_id=user_id,
        content=content_flags,
        reply_to_post=None,
        is_shadow_muted=False,
    )
    proc = NewPostProcessor(ctx)
    with patch.dict("sys.modules", {"main": fake_main}):
        await proc._apply_content_transformations()
    mock_transform.assert_not_awaited()
    assert proc.author_content.get("text") == content_flags["text"]


@pytest.mark.asyncio
async def test_post_processor_preserves_board_keyboard_on_retry_after():
    kb = MagicMock(name="board_kb")
    ctx = NewPostContext(
        bot_instance=AsyncMock(),
        board_id="b",
        user_id=55555,
        content={"type": "text", "text": "hello"},
        reply_to_post=None,
        is_shadow_muted=False,
    )
    proc = NewPostProcessor(ctx)
    proc.current_post_num = 101
    proc.author_content = {"type": "text", "text": "hello"}
    proc.board_keyboard = kb

    calls = []

    async def fake_send(cfg):
        calls.append(cfg)
        if len(calls) == 1:
            raise TelegramRetryAfter(method=MagicMock(), message="slow down", retry_after=0.05)
        return [(55555, MagicMock(message_id=999))]

    with patch("post_processor.send_message_to_users", side_effect=fake_send), \
         patch("post_processor.asyncio.sleep", new_callable=AsyncMock):
        await proc._send_to_author_with_fallback()

    assert len(calls) == 2
    assert calls[0].keyboard is kb
    assert calls[1].keyboard is kb


@pytest.mark.asyncio
async def test_post_processor_timeout_skips_blind_reenqueue_and_no_dup_save_to_memory(caplog):
    ctx = NewPostContext(
        bot_instance=AsyncMock(),
        board_id="b",
        user_id=77777,
        content={"type": "text", "text": "timeout post"},
        reply_to_post=None,
        is_shadow_muted=False,
    )
    proc = NewPostProcessor(ctx)
    proc.current_post_num = 202
    proc.recipients = {111}
    proc.final_content = {"type": "text", "text": "timeout post"}
    proc.author_content = {"type": "text", "text": "timeout post"}

    async def raise_timeout(cfg):
        raise TimeoutError("read timed out")

    with patch("post_processor.send_message_to_users", side_effect=raise_timeout), \
         caplog.at_level(logging.WARNING):
        await proc._send_to_author_with_fallback()

    assert proc._author_send_timed_out is True
    mock_enq = AsyncMock()
    with patch("delivery_manager.enqueue_board_message", mock_enq), \
         caplog.at_level(logging.WARNING):
        await proc._enqueue_and_notify()

    assert 77777 not in proc.recipients
    assert any("AUTHOR_DELIVERY_SKIP_TIMEOUT_DUP" in r.message for r in caplog.records)

    proc.author_results = [(77777, MagicMock(message_id=303))]
    with patch.object(proc, "_process_author_results", new_callable=AsyncMock) as mock_par:
        await proc._save_to_memory(datetime.now(UTC))
    mock_par.assert_not_awaited()


# ---------------------------------------------------------------------------
# 3. archive_manager: warning on no active channel + NEWS_CHANNEL_ID fallback
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_archive_manager_warns_and_falls_back_to_news_channel(isolated_test_db, caplog, monkeypatch):
    db = isolated_test_db
    archive_manager._INACCESSIBLE_CHANNELS.clear()
    archive_manager._BOT_INACCESSIBLE_CHANNELS.clear()
    archive_manager._LAST_MISSING_ARCHIVE_WARN_TS = 0.0

    now = time.time()
    await db.execute(
        "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, created_at, updated_at) VALUES (?, 'public_open', 'banned', ?, ?)",
        (-100900001, now, now),
    )
    bot = AsyncMock()
    bot.id = 1
    bot.token = "tok1"
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=444))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (7777, 'b', 1, '{}', ?)",
        (time.time(),),
    )

    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    monkeypatch.setattr(shared_state, "NEWS_CHANNEL_ID", 0, raising=False)
    monkeypatch.setattr(shared_state, "BEST_CHANNEL_ID", 0, raising=False)
    with patch.object(archive_manager, "ARCHIVE_CHANNEL_ID", archive_manager._DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT), \
         patch.object(archive_manager, "_LAST_SYNCED_ARCHIVE_CHANNEL_ID", None), \
         patch("news_channel_publisher.get_target_channels", return_value=[]), \
         caplog.at_level(logging.WARNING):
        await archive_manager.post_special_num_to_channel({"b": bot}, "b", 7777, 4, {"type": "text", "text": "quad"}, 1)

    assert not bot.send_message.called
    assert any("no active ARCHIVE_CHANNEL_ID" in r.message for r in caplog.records)

    # Now configure active NEWS_CHANNEL_ID and confirm safe fallback works
    fallback_news = -100988888
    monkeypatch.setenv("NEWS_CHANNEL_ID", str(fallback_news))
    archive_manager._LAST_MISSING_ARCHIVE_WARN_TS = 0.0
    caplog.clear()
    with patch.object(archive_manager, "ARCHIVE_CHANNEL_ID", archive_manager._DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT), \
         patch.object(archive_manager, "_LAST_SYNCED_ARCHIVE_CHANNEL_ID", None), \
         caplog.at_level(logging.WARNING):
        await archive_manager.post_special_num_to_channel({"b": bot}, "b", 7777, 4, {"type": "text", "text": "quad"}, 1)

    assert bot.send_message.called
    assert bot.send_message.call_args.args[0] == fallback_news
    assert any("falling back to NEWS_CHANNEL_ID" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_archive_manager_throttles_missing_public_open_warning_6h_and_on_state_change(isolated_test_db, caplog, monkeypatch):
    db = isolated_test_db
    archive_manager._INACCESSIBLE_CHANNELS.clear()
    archive_manager._BOT_INACCESSIBLE_CHANNELS.clear()
    archive_manager._LAST_MISSING_ARCHIVE_WARN_TS = 0.0
    archive_manager._LAST_MISSING_ARCHIVE_WARN_STATE = None

    now = time.time()
    await db.execute(
        "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, created_at, updated_at) VALUES (?, 'standby_private', 'banned', ?, ?)",
        (-100900010, now, now),
    )

    mono_val = {"t": 1000.0}
    monkeypatch.setattr(archive_manager.time, "monotonic", lambda: mono_val["t"])
    with patch.object(archive_manager, "ARCHIVE_CHANNEL_ID", archive_manager._DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT), \
         patch.object(archive_manager, "_LAST_SYNCED_ARCHIVE_CHANNEL_ID", None), \
         caplog.at_level(logging.WARNING, logger="archive_manager"):
        # First call warns
        assert await archive_manager._resolve_public_archive_channel_id() == 0
        # 2 minutes later (previously re-warned at 60s) -> throttled
        mono_val["t"] = 1120.0
        assert await archive_manager._resolve_public_archive_channel_id() == 0
        # 6 hours later -> warns again
        mono_val["t"] = 1000.0 + archive_manager._MISSING_ARCHIVE_WARN_COOLDOWN_SEC + 1.0
        assert await archive_manager._resolve_public_archive_channel_id() == 0
        # State change (another banned channel added) -> warns immediately
        await db.execute(
            "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, created_at, updated_at) VALUES (?, 'private_storage', 'banned', ?, ?)",
            (-100900011, now, now),
        )
        mono_val["t"] += 5.0
        assert await archive_manager._resolve_public_archive_channel_id() == 0

    warns = [r.message for r in caplog.records if "No active public_open archive channel" in r.message]
    assert len(warns) == 3
    assert "total=1" in warns[0]
    assert "total=2" in warns[2]


@pytest.mark.asyncio
async def test_archive_manager_caches_dead_fallback_news_channel(isolated_test_db, monkeypatch):
    db = isolated_test_db
    archive_manager._INACCESSIBLE_CHANNELS.clear()
    archive_manager._BOT_INACCESSIBLE_CHANNELS.clear()
    archive_manager._LAST_MISSING_ARCHIVE_WARN_TS = 0.0
    now = time.time()
    await db.execute(
        "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, created_at, updated_at) VALUES (?, 'public_open', 'banned', ?, ?)",
        (-100900002, now, now),
    )
    dead_news = -100977777
    monkeypatch.setenv("NEWS_CHANNEL_ID", str(dead_news))

    bot = AsyncMock()
    bot.id = 2
    bot.token = "tok2"
    bot.send_message = AsyncMock(side_effect=TelegramForbiddenError(method=MagicMock(), message="chat not found"))

    with patch.object(archive_manager, "ARCHIVE_CHANNEL_ID", archive_manager._DEFAULT_ARCHIVE_CHANNEL_ID_SNAPSHOT), \
         patch.object(archive_manager, "_LAST_SYNCED_ARCHIVE_CHANNEL_ID", None):
        await archive_manager.post_special_num_to_channel({"b": bot}, "b", 7778, 4, {"type": "text", "text": "quad"}, 1)

    assert dead_news in archive_manager._INACCESSIBLE_CHANNELS
    archive_manager._INACCESSIBLE_CHANNELS.discard(dead_news)


# ---------------------------------------------------------------------------
# 4. broadcaster: timeout deprioritization, retry cap, INFO log on timeouts
# ---------------------------------------------------------------------------

def test_broadcaster_deprioritizes_recent_timeouts():
    broadcaster._RECENT_TIMEOUT_UIDS.clear()
    broadcaster._record_recent_timeout_uid(1)
    broadcaster._record_recent_timeout_uid(10)
    with patch("delivery_manager._split_recipients_for_delivery", return_value=([1, 2, 3], [10, 11, 12])):
        ordered, p_cnt, pass_cnt = broadcaster._order_recipients_for_delivery("b", [1, 2, 3, 10, 11, 12])
    assert p_cnt == 3 and pass_cnt == 3
    assert ordered == [2, 3, 1, 11, 12, 10]
    broadcaster._RECENT_TIMEOUT_UIDS.clear()


@pytest.mark.asyncio
async def test_broadcaster_caps_timeout_retries_and_logs_info(caplog):
    broadcaster._RECENT_TIMEOUT_UIDS.clear()
    cfg = shared_state.BroadcastConfig(
        bot_instance=AsyncMock(),
        board_id="b",
        recipients={42},
        content={"type": "text", "text": "slow user"},
        verbose=False,
    )
    b_entry = {"users": {"banned": set(), "active": {42}}, "user_settings": {}}
    with patch.dict(broadcaster.board_data, {"b": b_entry}, clear=False):
        bc = broadcaster.MessageBroadcaster(cfg)
        bc.b_data = b_entry
        with patch.object(bc, "_send_one_guarded", new_callable=AsyncMock, return_value=asyncio.TimeoutError("timeout")) as mock_send, \
             patch("broadcaster.asyncio.sleep", new_callable=AsyncMock), \
             caplog.at_level(logging.INFO, logger="runtime"):
            await bc.broadcast()

    # 1 initial attempt + 2 timeout retries = 3 total (capped below DELIVERY_MAX_RECIPIENT_RETRIES=5)
    assert mock_send.await_count == 3
    assert bc.stats["timeouts"] == 3
    assert bc.stats["retries"] == 2
    assert bc.stats["errors"] == 1
    assert any(r.levelname == "INFO" and "delivery_result" in r.message for r in caplog.records)
    broadcaster._RECENT_TIMEOUT_UIDS.clear()


# ---------------------------------------------------------------------------
# 5. HTML / Markdown table & <code> escaping
# ---------------------------------------------------------------------------

def test_clean_html_for_tg_code_generics_tables_and_dotall_bold():
    assert clean_html_for_tg("`List<T>`") == "<code>List&lt;T&gt;</code>"
    assert clean_html_for_tg("`a & b`") == "<code>a &amp; b</code>"
    assert clean_html_for_tg("**bold\nmulti**") == "<b>bold\nmulti</b>"
    table_html = "<table><tr><th>Col1</th><th>Col2</th></tr><tr><td>A</td><td>1</td></tr><tr><td>B</td><td>2</td></tr></table>"
    assert clean_html_for_tg(table_html) == "Col1 | Col2\nA | 1\nB | 2"
    spaced_table = "<table>\n  <tr>\n    <td>X</td>\n    <td>Y</td>\n  </tr>\n  <tr>\n    <td>1</td>\n    <td>2</td>\n  </tr>\n</table>"
    assert clean_html_for_tg(spaced_table) == "X | Y\n1 | 2"


def test_convert_site_tags_table_vs_spoiler():
    assert convert_site_tags_to_telegram("| a || b |") == "| a || b |"
    assert convert_site_tags_to_telegram("| a || b |\n| c || d |") == "| a || b |\n| c || d |"
    assert convert_site_tags_to_telegram("||secret||") == "<tg-spoiler>secret</tg-spoiler>"
    assert convert_site_tags_to_telegram("||a|| and ||b||") == "<tg-spoiler>a</tg-spoiler> and <tg-spoiler>b</tg-spoiler>"
    assert convert_site_tags_to_telegram("||multi\nline||") == "<tg-spoiler>multi\nline</tg-spoiler>"
    mixed = "| h1 || h2 |\n||real spoiler||"
    assert convert_site_tags_to_telegram(mixed) == "| h1 || h2 |\n<tg-spoiler>real spoiler</tg-spoiler>"


# ---------------------------------------------------------------------------
# 6. get_thread_op_by_post_num raise_on_db_error
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_thread_op_by_post_num_error_handling(caplog):
    err = sqlite3.OperationalError("database is locked")
    with patch("common.db_pool.get_pool", side_effect=err), caplog.at_level(logging.WARNING):
        res = await get_thread_op_by_post_num(12345)
        assert res is None
    assert any("get_thread_op_by_post_num(12345) DB error" in r.message for r in caplog.records)

    with patch("common.db_pool.get_pool", side_effect=err):
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            await get_thread_op_by_post_num(12345, raise_on_db_error=True)


# ---------------------------------------------------------------------------
# 7. Bayan: post_num backfill, sha256 fallback, album batch, multi-reply, media_group None
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bayan_sha256_fallback_and_first_post_num_and_album_batch(isolated_test_db):
    db = isolated_test_db
    await db.execute(
        "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'photo', ?)",
        ("deadbeefsha256", "fid_1", time.time()),
    )

    c1 = await register_media_repost("b", "uniq_1", file_id="fid_1")
    assert c1 == 1
    await register_media_repost("b", "uniq_1", post_num=501, file_id="fid_1", increment=False)

    # Different file_unique_id but same sha256 -> detected as repost #2
    c2 = await register_media_repost("b", "uniq_2", sha256="deadbeefsha256")
    assert c2 == 2

    async with db.execute(
        "SELECT first_post_num FROM MediaReposts WHERE board_id = 'b' AND file_unique_id = 'uniq_1'"
    ) as cur:
        assert (await cur.fetchone())[0] == 501

    async with db.execute(
        "SELECT first_post_num, times FROM MediaReposts WHERE board_id = 'b' AND file_unique_id = 'sha256:deadbeefsha256'"
    ) as cur:
        row = await cur.fetchone()
        assert row == (501, 2)

    cnt = await register_media_reposts_batch("b", ["alb_u1", "alb_u2", "alb_u1"], post_num=600)
    assert cnt == 2
    async with db.execute(
        "SELECT file_unique_id, first_post_num FROM MediaReposts WHERE board_id = 'b' AND file_unique_id IN ('alb_u1', 'alb_u2') ORDER BY file_unique_id"
    ) as cur:
        assert await cur.fetchall() == [("alb_u1", 600), ("alb_u2", 600)]


@pytest.mark.asyncio
async def test_multi_reply_registers_bayan_once_and_backfills_post_num():
    import handlers.message_router as mr

    msg = MagicMock(spec=Message)
    msg.message_id = 500
    msg.text = None
    msg.caption = ">>100 first\n>>101 second"
    msg.html_text = None
    msg.caption_html_text = ">>100 first\n>>101 second"
    msg.content_type = "photo"
    photo = MagicMock(file_id="mr_fid_1", file_unique_id="mr_uniq_1")
    msg.photo = [photo]
    msg.chat = MagicMock(id=4242, type="private")
    msg.from_user = User(id=4242, is_bot=False, first_name="Anon")
    msg.reply_to_message = None
    msg.media_group_id = None
    msg.forward_from = None
    msg.forward_from_chat = None
    msg.forward_origin = None
    msg.forward_date = None
    msg.forward_sender_name = None
    msg.sticker = None
    msg.bot = MagicMock(id=999)
    msg.delete = AsyncMock()
    msg.answer = AsyncMock()

    b_state = {
        "users": {"active": {4242}, "banned": set()},
        "mutes": {},
        "shadow_mutes": {},
        "user_state": {},
        "user_settings": {},
        "last_activity": {},
        "single_photo_counter": {4242: 0},
    }
    repost_mock = AsyncMock(return_value=3)
    pnp_calls = []

    async def fake_pnp(params):
        pnp_calls.append(params)
        return 7000 + len(pnp_calls)

    with patch.object(mr, "board_data", {"b": b_state}), \
         patch.object(mr, "messages_storage", {100: {"content": {}}, 101: {"content": {}}}), \
         patch.object(mr, "is_admin", return_value=False), \
         patch.object(mr, "get_pool", new_callable=AsyncMock), \
         patch.object(mr, "check_spam", new_callable=AsyncMock, return_value=True), \
         patch.object(mr, "_get_user_active_items", new_callable=AsyncMock, return_value={}), \
         patch.object(mr, "is_user_in_memory_shadow_muted", return_value=False), \
         patch("common.database.get_shadow_mute_info", new_callable=AsyncMock, return_value={"is_muted": False}), \
         patch.object(mr, "is_spam_filtered", return_value=False), \
         patch.object(mr, "build_quick_quote_info", new_callable=AsyncMock, return_value=None), \
         patch.object(mr, "add_or_activate_user", new_callable=AsyncMock), \
         patch.object(mr, "process_new_post", side_effect=fake_pnp), \
         patch.object(mr, "spawn_task", side_effect=lambda c: c.close() if hasattr(c, "close") else None), \
         patch("common.database.register_media_repost", repost_mock), \
         patch("handlers.message_router.asyncio.sleep", new_callable=AsyncMock), \
         patch("anchor_bot.anchor_tick", return_value=False):
        await mr.handle_message(msg, board_id="b", stream="ru")

    assert len(pnp_calls) == 2
    assert pnp_calls[0].content["repost_count"] == 3
    assert "repost_count" not in pnp_calls[1].content
    assert repost_mock.await_count == 2
    assert repost_mock.await_args_list[0].kwargs.get("file_id") == "mr_fid_1"
    assert repost_mock.await_args_list[1].kwargs.get("post_num") == 7001
    assert repost_mock.await_args_list[1].kwargs.get("increment") is False


@pytest.mark.asyncio
async def test_handle_media_group_init_missing_board_returns_none():
    import handlers.message_router as mr

    msg = MagicMock(spec=Message)
    msg.media_group_id = "mg_missing_board"
    msg.from_user = User(id=123, is_bot=False, first_name="A")
    msg.chat = MagicMock(id=123)
    msg.delete = AsyncMock()
    with patch.object(mr, "board_data", {}):
        res = await mr.handle_media_group_init(msg, board_id="no_such_board")
    assert res is None


# ---------------------------------------------------------------------------
# 8. isascii() guards against non-ASCII Unicode digits
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_isascii_digit_guards(isolated_test_db, monkeypatch):
    arabic_digits = "\u0661\u0662\u0663\u0664\u0665\u0666\u0667"
    assert parse_channel_id(f"-{arabic_digits}") is None
    assert parse_channel_id("-10012345") == -10012345
    assert parse_channel_id("--12345") is None
    assert parse_admins(f"123,{arabic_digits},456") == {123, 456}

    monkeypatch.setenv("ADMINS", f"111,{arabic_digits},222")
    import importlib.util
    import pathlib
    cfg_path = pathlib.Path(__file__).resolve().parents[1] / "common" / "config.py"
    spec = importlib.util.spec_from_file_location("_wave5_cfg_check", cfg_path)
    assert spec and spec.loader
    isolated_cfg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(isolated_cfg)
    assert isolated_cfg.ADMIN_IDS == {111, 222}

    assert await resolve_referral_code(isolated_test_db, arabic_digits) is None
    assert await resolve_referral_code(isolated_test_db, "1234567") == 1234567
    assert await get_user_id_by_referral_code(isolated_test_db, arabic_digits) is None
    assert await get_user_id_by_referral_code(isolated_test_db, "1234567") == 1234567
    assert await bot_helpers.resolve_target_user_id(isolated_test_db, arabic_digits) is None
