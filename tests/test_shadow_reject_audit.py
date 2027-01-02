"""Tests for ShadowRejectLogs persistence, retention, capture points, and /shadowlog admin gate."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.database as cdb
import handlers.message_router as mr
import shadow_audit
import shared_state
from common.shadow_reject_store import (
    get_shadow_reject_log_by_id,
    get_shadow_reject_logs,
    get_shadow_reject_stats,
    get_shadow_reject_user_summary,
    record_shadow_reject_log,
)


@pytest.mark.asyncio
async def test_record_shadow_reject_log_isolates_from_posts_and_resolves_db_reason(isolated_test_db):
    uid = 99887766
    await cdb.add_or_activate_user(uid, "b")
    await cdb.apply_shadow_mute(uid, "b", duration_seconds=1200.0, reason="Текстовый копро-вайп")

    shared_state.shadow_fake_post_counters.clear()
    with patch("handlers.message_router.send_message_to_users", AsyncMock(return_value={})), \
         patch("handlers.message_router.format_header", AsyncMock(return_value="<b>Anon</b> #101")), \
         patch("handlers.message_router.asyncio.sleep", AsyncMock()):
        ctx = shared_state.ShadowRejectContext(
            bot=MagicMock(),
            board_id="b",
            user_id=uid,
            content={"type": "photo", "file_id": "fid_test_photo", "caption": "скрытый текст"},
            reply_to_post=None,
            stream="ru",
            drop_source="early_drop:shadow_mute",
            drop_reason="shadow_mute (RAM)",
        )
        await mr.process_shadow_reject(ctx)
        await asyncio.sleep(0.05)

    # Posts must remain empty; ShadowRejectLogs must capture everything.
    async with isolated_test_db.execute("SELECT COUNT(*) FROM Posts WHERE author_id = ?", (uid,)) as cur:
        assert (await cur.fetchone())[0] == 0

    rows = await get_shadow_reject_logs(user_id=uid)
    assert len(rows) == 1
    row = rows[0]
    assert row["user_id"] == uid
    assert row["board_id"] == "b"
    assert row["content_type"] == "photo"
    assert row["file_id"] == "fid_test_photo"
    assert "скрытый текст" in row["text_content"]
    assert row["drop_source"] == "early_drop:shadow_mute"
    assert row["drop_reason"] == "Текстовый копро-вайп"
    assert row["fake_post_num"] is not None

    by_id = await get_shadow_reject_log_by_id(row["id"])
    assert by_id is not None
    assert by_id["id"] == row["id"]


@pytest.mark.asyncio
async def test_shadow_reject_stats_summary_and_retention(isolated_test_db):
    uid1 = 11223344
    uid2 = 22334455
    now = time.time()

    await record_shadow_reject_log(
        uid1, "b", {"type": "text", "text": "fresh drop 1"},
        fake_post_num=501, drop_source="early_drop:shadow_mute", drop_reason="spam", created_at=now - 60,
    )
    await record_shadow_reject_log(
        uid1, "b", {"type": "media_group", "caption": "album cap", "media": [{"type": "photo", "file_id": "p1"}, {"type": "video", "file_id": "v2"}]},
        fake_post_num=502, drop_source="mediagroup:shadow_media", drop_reason="Users.shadow_ban_media=1", created_at=now - 30,
    )
    await record_shadow_reject_log(
        uid2, "sex", {"type": "photo", "file_id": "p_old"},
        fake_post_num=400, drop_source="early_drop:shadow_media", drop_reason="shadow_ban_media=1", created_at=now - 20 * 86400,
    )

    stats = await get_shadow_reject_stats(hours=24, now_ts=now)
    assert len(stats) == 1
    assert stats[0]["user_id"] == uid1
    assert stats[0]["drop_count"] == 2

    summary = await get_shadow_reject_user_summary(uid1, now_ts=now)
    assert summary["count_24h"] == 2
    assert summary["count_7d"] == 2
    assert summary["total"] == 2
    assert summary["last_source"] == "mediagroup:shadow_media"

    media_rows = await get_shadow_reject_logs(user_id=uid1, media_only=True)
    assert len(media_rows) == 1
    assert media_rows[0]["file_id"] == "p1"
    assert len(media_rows[0]["meta"]["media_items"]) == 2

    deleted = await cdb.clean_old_shadow_reject_logs(retention_days=14)
    assert deleted == 1
    assert await get_shadow_reject_logs(user_id=uid2) == []
    assert len(await get_shadow_reject_logs(user_id=uid1)) == 2


@pytest.mark.asyncio
async def test_early_media_ban_and_media_group_init_record_logs(isolated_test_db):
    uid = 33445566
    board_id = "b"
    shared_state.board_data[board_id] = {
        "shadow_mutes": {},
        "mutes": {},
        "users": {"active": {uid}, "banned": set()},
        "user_settings": {uid: {"shadow_media": True, "shadow_gif": False, "shadow_sticker": False}},
    }

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=uid, is_bot=False)
    msg.chat = SimpleNamespace(id=uid, type="private")
    msg.bot = MagicMock(id=777)
    msg.content_type = "photo"
    msg.text = None
    msg.caption = "проверка медиабана"
    msg.html_text = "проверка медиабана"
    msg.photo = [SimpleNamespace(file_id="fid_photo_ban", file_name="x.jpg", mime_type="image/jpeg")]
    msg.reply_to_message = None
    msg.delete = AsyncMock()

    real_sleep = asyncio.sleep
    with patch("handlers.message_router.is_admin", return_value=False), \
         patch("handlers.message_router.send_message_to_users", AsyncMock(return_value={})), \
         patch("handlers.message_router.format_header", AsyncMock(return_value="<b>Anon</b> #200")), \
         patch("handlers.message_router.asyncio.sleep", AsyncMock()):
        await mr.handle_message(msg, board_id=board_id)
        await real_sleep(0.1)

    rows = await get_shadow_reject_logs(user_id=uid)
    assert len(rows) == 1
    assert rows[0]["drop_source"] == "early_drop:shadow_media"
    assert rows[0]["drop_reason"] == "Users.shadow_ban_media=1"
    assert rows[0]["file_id"] == "fid_photo_ban"
    assert "проверка медиабана" in rows[0]["text_content"]

    # Also test media_group early shadowmute capture
    uid_mg = 44556677
    mr.set_in_memory_shadow_mute(uid_mg, board_id, time.time() + 600.0)
    mg_msg = MagicMock()
    mg_msg.from_user = SimpleNamespace(id=uid_mg, is_bot=False)
    mg_msg.chat = SimpleNamespace(id=uid_mg, type="private")
    mg_msg.bot = MagicMock(id=777)
    mg_msg.media_group_id = "mg_drop_1"
    mg_msg.content_type = "photo"
    mg_msg.text = None
    mg_msg.caption = "альбом в шедоумуте"
    mg_msg.html_text = "альбом в шедоумуте"
    mg_msg.photo = [SimpleNamespace(file_id="fid_mg_1", file_name=None, mime_type=None)]
    mg_msg.delete = AsyncMock()

    with patch("handlers.message_router.is_admin", return_value=False):
        await mr.handle_media_group_init(mg_msg, board_id=board_id)
        await asyncio.sleep(0.05)

    mg_rows = await get_shadow_reject_logs(user_id=uid_mg)
    assert len(mg_rows) == 1
    assert mg_rows[0]["drop_source"] == "media_group:shadow_mute"
    assert mg_rows[0]["file_id"] == "fid_mg_1"
    assert mg_rows[0]["meta"]["media_group_id"] == "mg_drop_1"
    mr._in_memory_shadow_muted_users.clear()


@pytest.mark.asyncio
async def test_shadow_audit_admin_gate_and_unbanmedia(isolated_test_db):
    uid = 55667788
    admin_id = 101010
    non_admin_id = 202020
    board_id = "b"

    await cdb.add_or_activate_user(uid, board_id)
    await cdb.update_user_settings_db(uid, board_id, shadow_media=1)
    shared_state.board_data[board_id] = {
        "shadow_mutes": {},
        "mutes": {},
        "users": {"active": {uid}, "banned": set()},
        "user_settings": {uid: {"shadow_media": True, "shadow_gif": False, "shadow_sticker": False}},
    }

    await record_shadow_reject_log(
        uid,
        board_id,
        {"type": "text", "text": '<a href="https://t.me/+secret">жми</a> <script>x</script> 1 < 5'},
        fake_post_num=777,
        drop_source="early_drop:shadow_media",
        drop_reason="Users.shadow_ban_media=1",
    )

    # Non-admin must get zero reply and message deleted
    non_admin_msg = MagicMock()
    non_admin_msg.from_user = SimpleNamespace(id=non_admin_id)
    non_admin_msg.text = "/shadowlog"
    non_admin_msg.caption = None
    non_admin_msg.answer = AsyncMock()
    non_admin_msg.delete = AsyncMock()
    with patch("shadow_audit.is_admin", return_value=False):
        await shadow_audit.cmd_shadowlog(non_admin_msg, board_id=board_id)
    non_admin_msg.answer.assert_not_awaited()
    non_admin_msg.delete.assert_awaited_once()

    # Admin gets rendered overview + hidden URL safely escaped
    admin_msg = MagicMock()
    admin_msg.from_user = SimpleNamespace(id=admin_id)
    admin_msg.chat = SimpleNamespace(id=admin_id)
    admin_msg.text = f"/shadowlog {uid}"
    admin_msg.caption = None
    admin_msg.reply_to_message = None
    admin_msg.answer = AsyncMock()
    admin_msg.delete = AsyncMock()
    with patch("shadow_audit.is_admin", return_value=True):
        await shadow_audit.cmd_shadowlog(admin_msg, board_id=board_id)
    admin_msg.answer.assert_awaited_once()
    sent_html = admin_msg.answer.call_args[0][0]
    assert "https://t.me/+secret" in sent_html
    assert "<script>" not in sent_html
    assert "1 &lt; 5" in sent_html

    # Unban media callback clears DB + RAM
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=admin_id)
    cb.data = f"shlog:unbanmedia:{uid}:{board_id}"
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()
    with patch("shadow_audit.is_admin", return_value=True):
        await shadow_audit.cb_shadowlog(cb, board_id=board_id)

    assert shared_state.board_data[board_id]["user_settings"][uid]["shadow_media"] is False
    async with isolated_test_db.execute("SELECT shadow_ban_media FROM Users WHERE user_id = ?", (uid,)) as cur:
        assert (await cur.fetchone())[0] == 0
