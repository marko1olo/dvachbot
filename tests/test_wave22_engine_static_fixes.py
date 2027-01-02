# -*- coding: utf-8 -*-
"""Regression tests for Wave 22 engine/static undefined-name and global-cleanup fixes."""

import json
import time
import typing
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bot_helpers
import criminal_syndicate_engine
import shared_state
from site_tgach import neuro_moderator

UTC = timezone.utc


@pytest.mark.asyncio
async def test_restore_temp_deepcheck_shadow_enqueues_broadcast(isolated_test_db):
    """_restore_temp_deepcheck_shadow must resolve get_pool and enqueue restored posts into BroadcastQueue."""
    db = isolated_test_db
    file_id = "fid_wave22_shadow_001"
    now_ts = time.time()

    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)",
        ("b", "Random"),
    )
    content = json.dumps({"type": "photo", "text": "test", "deepcheck_temp_shadow": True})
    cursor = await db.execute(
        """
        INSERT INTO Posts (board_id, author_id, content, text_content, timestamp, is_shadow)
        VALUES (?, ?, ?, ?, ?, 1)
        """,
        ("b", 123456, content, "test", now_ts),
    )
    post_num = cursor.lastrowid
    await db.execute(
        """
        INSERT INTO PostFiles (post_num, file_type, original_file_id)
        VALUES (?, ?, ?)
        """,
        (post_num, "photo", file_id),
    )

    assert callable(neuro_moderator.get_pool)

    await neuro_moderator._restore_temp_deepcheck_shadow(file_id)

    async with db.execute(
        "SELECT post_num FROM BroadcastQueue WHERE post_num = ?",
        (post_num,),
    ) as cur:
        bq_row = await cur.fetchone()
    assert bq_row is not None and bq_row[0] == post_num

    async with db.execute(
        "SELECT is_shadow, content FROM Posts WHERE post_num = ?",
        (post_num,),
    ) as cur:
        post_row = await cur.fetchone()
    assert post_row is not None
    assert post_row[0] == 0
    restored_content = json.loads(post_row[1])
    assert "deepcheck_temp_shadow" not in restored_content


def test_criminal_syndicate_type_hints_resolve_set():
    """typing.get_type_hints must resolve Set annotations without NameError."""
    hints_iso = typing.get_type_hints(criminal_syndicate_engine._get_isolated_user_ids_safe)
    assert "user_ids" in hints_iso
    assert hints_iso["return"] == typing.Set[int]

    hints_fmt = typing.get_type_hints(criminal_syndicate_engine._format_masked_anon_label)
    assert hints_fmt["isolated_ids"] == typing.Set[int]


@pytest.mark.asyncio
async def test_bot_helpers_check_cooldown_uses_defined_mode_cooldown(monkeypatch):
    """check_cooldown must enforce MODE_COOLDOWN without NameError."""
    assert bot_helpers.MODE_COOLDOWN == 3600

    board_id = "wave22_cd_test"
    saved_board = shared_state.board_data.get(board_id)
    shared_state.board_data[board_id] = {
        "last_mode_activation": datetime.now(UTC),
    }

    captured_coros = []

    def _capture_spawn(coro):
        captured_coros.append(coro)
        coro.close()
        return MagicMock()

    msg = MagicMock()
    msg.from_user = MagicMock(id=999999991)
    msg.answer = AsyncMock(return_value=MagicMock())
    msg.delete = AsyncMock()

    monkeypatch.setattr(bot_helpers, "is_admin", lambda uid, bid=None: False)
    monkeypatch.setattr(bot_helpers, "spawn_task", _capture_spawn)

    try:
        allowed_recent = await bot_helpers.check_cooldown(msg, board_id)
        assert allowed_recent is False
        msg.answer.assert_awaited_once()
        assert len(captured_coros) == 1

        shared_state.board_data[board_id]["last_mode_activation"] = (
            datetime.now(UTC) - timedelta(seconds=bot_helpers.MODE_COOLDOWN + 5)
        )
        allowed_expired = await bot_helpers.check_cooldown(msg, board_id)
        assert allowed_expired is True
    finally:
        if saved_board is None:
            shared_state.board_data.pop(board_id, None)
        else:
            shared_state.board_data[board_id] = saved_board


@pytest.mark.asyncio
async def test_bot_helpers_db_helpers_and_git_backup(isolated_test_db, monkeypatch):
    """bot_helpers DB imports, get_author_id_by_reply, send_moderation_notice, and git_commit_and_push_db resolve cleanly."""
    db = isolated_test_db
    for helper_name in (
        "log_global_event",
        "get_post_info_by_copy",
        "get_post_by_num",
        "get_post_author_by_copy",
    ):
        assert callable(getattr(bot_helpers, helper_name))

    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)",
        ("b", "Random"),
    )
    author_id = 42424242
    recipient_id = -100777888999
    reply_mid = 551122
    content = json.dumps({"type": "text", "text": "reply target"})
    cursor = await db.execute(
        """
        INSERT INTO Posts (board_id, author_id, content, text_content, timestamp)
        VALUES (?, ?, ?, ?, ?)
        """,
        ("b", author_id, content, "reply target", time.time()),
    )
    post_num = cursor.lastrowid
    await db.execute(
        """
        INSERT INTO PostCopies (post_num, recipient_id, message_id)
        VALUES (?, ?, ?)
        """,
        (post_num, recipient_id, reply_mid),
    )

    msg = MagicMock()
    msg.reply_to_message = MagicMock()
    msg.reply_to_message.chat = MagicMock(id=recipient_id)
    msg.reply_to_message.message_id = reply_mid

    lookup_key = (recipient_id, reply_mid)
    shared_state.message_to_post.pop(lookup_key, None)
    resolved_author = await bot_helpers.get_author_id_by_reply(msg)
    assert resolved_author == author_id

    # Exercise send_moderation_notice -> spawn_task(log_global_event(...))
    captured_log_coros = []

    def _capture_log(coro):
        captured_log_coros.append(coro)
        return MagicMock()

    board_id = "wave22_mod_test"
    saved_board = shared_state.board_data.get(board_id)
    shared_state.board_data[board_id] = {"users": {"active": {111}}}
    try:
        with patch.object(bot_helpers, "spawn_task", side_effect=_capture_log), \
             patch.object(bot_helpers, "create_post", AsyncMock(return_value=0)):
            await bot_helpers.send_moderation_notice(author_id, "ban", board_id)
        assert len(captured_log_coros) == 1
        for coro in captured_log_coros:
            await coro
    finally:
        if saved_board is None:
            shared_state.board_data.pop(board_id, None)
        else:
            shared_state.board_data[board_id] = saved_board

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert await bot_helpers.git_commit_and_push_db() is False
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-non-secret-token")
    assert await bot_helpers.git_commit_and_push_db() is False
