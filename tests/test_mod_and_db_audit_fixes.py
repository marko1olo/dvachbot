# -*- coding: utf-8 -*-
"""Regression tests for Mutes dedup migration, STOP_WORDS_FLOOD logs, snitch self-pardon guard, and votemute quorum."""

import logging
import re
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import types
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, User

import admin_manager
import common.database as db_mod
import common.spam_filter as sf
import votemute_engine
from shared_state import board_data


@pytest.mark.asyncio
async def test_mutes_dedup_migration_and_unique_index(isolated_test_db):
    """
    Deduplication migration collapses duplicate NULL and '' thread_id rows per
    (user_id, board_id, mute_type, COALESCE(thread_id, '')), keeping max expires_at
    (tie-break max rowid), leaves distinct non-empty thread_id rows untouched,
    and creates a unique expression index rejecting subsequent duplicates.
    """
    db = isolated_test_db

    # Drop the unique index to simulate a pre-migration legacy database.
    await db.execute("DROP INDEX IF EXISTS idx_mutes_unique_coalesce")
    await db.execute("DELETE FROM Mutes")

    # User 90001: NULL duplicates + '' row with highest expires_at ('' must win).
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90001, 'b', 'shadow', NULL, 1000.0, 'old_null')"
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90001, 'b', 'shadow', NULL, 5000.0, 'max_null')"
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90001, 'b', 'shadow', NULL, 2000.0, 'mid_null')"
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90001, 'b', 'shadow', '', 9999.0, 'winner_empty')"
    )

    # User 90002: same max expires_at tie-break -> highest rowid wins.
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90002, 'b', 'shadow', NULL, 7000.0, 'tie_earlier')"
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90002, 'b', 'shadow', NULL, 7000.0, 'tie_later')"
    )

    # User 90003: distinct non-empty thread_id must not collide with NULL.
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90003, 'b', 'mute', NULL, 4000.0, 'global_thread')"
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (90003, 'b', 'mute', '12345', 3000.0, 'specific_thread')"
    )
    await db.commit()

    # Run migration twice to confirm idempotency.
    await db_mod._apply_migrations(db)
    await db_mod._apply_migrations(db)
    await db.commit()

    async with db.execute("SELECT user_id, thread_id, expires_at, reason FROM Mutes ORDER BY user_id, thread_id") as cur:
        rows = await cur.fetchall()

    assert len(rows) == 4
    by_user = {}
    for uid, tid, exp, reason in rows:
        by_user.setdefault(uid, []).append((tid, exp, reason))

    assert by_user[90001] == [("", 9999.0, "winner_empty")]
    assert by_user[90002] == [(None, 7000.0, "tie_later")]
    assert sorted(by_user[90003], key=lambda r: r[0] or "") == [
        (None, 4000.0, "global_thread"),
        ("12345", 3000.0, "specific_thread"),
    ]

    # Unique index rejects duplicate NULL insert into existing '' row.
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at) VALUES (90001, 'b', 'shadow', NULL, 12345.0)"
        )
    # Unique index rejects duplicate '' insert into existing NULL row.
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at) VALUES (90002, 'b', 'shadow', '', 12345.0)"
        )
    # Unique index rejects duplicate non-empty thread_id insert.
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at) VALUES (90003, 'b', 'mute', '12345', 12345.0)"
        )


@pytest.mark.asyncio
async def test_stop_words_flood_logs_effective_and_requested(isolated_test_db, caplog):
    """STOP_WORDS_FLOOD applies shadowmute first and logs effective=<capped>s (requested=3600s)."""
    user_id = 880101
    board_id = "b"
    now = time.time()
    sf.clear_in_memory_shadow_mutes(user_id)

    with caplog.at_level(logging.WARNING), \
         patch("bot_helpers.is_admin", return_value=False), \
         patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
         patch("common.spam_filter.check_flood", return_value=(False, "")), \
         patch("common.spam_filter.check_short_gibberish_flood", return_value=(False, "", 0)), \
         patch("common.spam_filter.check_link_or_ad_spam", return_value=(False, "")), \
         patch("common.spam_filter.check_beggar_phishing_spam", return_value=(False, "")), \
         patch("common.spam_filter.check_stop_words_violation", return_value=(True, "Спам стоп-словами", 3600)):
        should_mute, reason, expires_at = await sf.evaluate_message_for_autoshadowmute(
            user_id=user_id,
            board_id=board_id,
            content="stopword spam text",
            msg_type="text",
            raw_content_type="text",
            now_ts=now,
            posts_count=10,
        )

    sf.clear_in_memory_shadow_mutes(user_id)

    assert should_mute is True
    assert reason == "Спам стоп-словами"
    assert expires_at > now

    matched_records = [
        r.getMessage() for r in caplog.records
        if "SPAM_FILTER_TRIGGER: STOP_WORDS_FLOOD" in r.getMessage()
    ]
    assert len(matched_records) == 1
    msg = matched_records[0]
    m = re.search(r"effective=(\d+)s \(requested=3600s\)", msg)
    assert m is not None, f"Unexpected STOP_WORDS_FLOOD log: {msg}"
    eff_sec = int(m.group(1))
    assert 1790 <= eff_sec <= 1810, f"Expected single-board capped effective duration ~1800s, got {eff_sec}s"
    assert "duration=" not in msg


@pytest.mark.asyncio
async def test_snitch_pardon_blocks_admin_self_pardon(isolated_test_db):
    """Admin cannot pardon themselves via snitch:pardon; DB and message remain untouched."""
    db = isolated_test_db
    admin_id = 777555
    board_id = "b"
    future_ts = int(time.time() + 3600)

    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, status, cursed_until, shadow_ban_media) VALUES (?, ?, 'active', ?, 1)",
        (admin_id, board_id, future_ts),
    )
    await db.commit()
    board_data.setdefault(board_id, {}).setdefault("mutes", {})[admin_id] = future_ts

    msg = MagicMock(spec=types.Message)
    msg.chat = Chat(id=admin_id, type="private")
    msg.message_id = 42
    msg.html_text = "🚨 <b>АВТОСТУКАЧ</b>"
    msg.text = "АВТОСТУКАЧ"
    msg.edit_text = AsyncMock()
    msg.edit_caption = AsyncMock()

    cb = MagicMock(spec=types.CallbackQuery)
    cb.data = f"snitch:pardon:{admin_id}:{board_id}:999"
    cb.from_user = User(id=admin_id, is_bot=False, first_name="Admin", username="self_admin")
    cb.message = msg
    cb.bot = AsyncMock()
    cb.answer = AsyncMock()

    with patch("bot_helpers.is_admin", return_value=True), \
         patch("admin_manager.safe_callback_answer", new_callable=AsyncMock) as mock_ans:
        await admin_manager.handle_snitch_callback(cb)

    mock_ans.assert_awaited_once_with(
        cb,
        "⛔ Нельзя размутить самого себя через Автостукача.",
        show_alert=True,
    )
    msg.edit_text.assert_not_called()
    msg.edit_caption.assert_not_called()

    async with db.execute(
        "SELECT cursed_until, shadow_ban_media FROM Users WHERE user_id = ? AND board_id = ?",
        (admin_id, board_id),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    assert row[0] == future_ts
    assert row[1] == 1
    assert board_data[board_id]["mutes"][admin_id] == future_ts


@pytest.mark.asyncio
async def test_snitch_callback_edit_error_logging(isolated_test_db, caplog):
    """Logs exception class name on empty edit error and suppresses 'message is not modified' noise."""
    admin_id = 777600
    target_id = 777601
    board_id = "b"
    await db_mod.add_or_activate_user(target_id, board_id)

    def _make_cb(edit_side_effect):
        msg = MagicMock(spec=types.Message)
        msg.chat = Chat(id=admin_id, type="private")
        msg.message_id = 55
        msg.photo = None
        msg.caption = None
        msg.html_text = "🚨 Card"
        msg.text = "Card"
        msg.edit_text = AsyncMock(side_effect=edit_side_effect)
        msg.edit_reply_markup = AsyncMock()

        cb = MagicMock(spec=types.CallbackQuery)
        cb.data = f"snitch:mute1h:{target_id}:{board_id}:12"
        cb.from_user = User(id=admin_id, is_bot=False, first_name="Admin", username="mod")
        cb.message = msg
        cb.bot = AsyncMock()
        cb.answer = AsyncMock()
        return cb

    # Case 1: empty error message -> class name still logged
    caplog.clear()
    with caplog.at_level(logging.WARNING), \
         patch("bot_helpers.is_admin", return_value=True), \
         patch("admin_manager.safe_callback_answer", new_callable=AsyncMock):
        await admin_manager.handle_snitch_callback(_make_cb(RuntimeError("")))

    assert any("Failed to edit message: RuntimeError" in r.getMessage() for r in caplog.records)

    # Case 2: "message is not modified" -> no warning logged
    caplog.clear()
    not_mod = TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified")
    with caplog.at_level(logging.WARNING), \
         patch("bot_helpers.is_admin", return_value=True), \
         patch("admin_manager.safe_callback_answer", new_callable=AsyncMock):
        await admin_manager.handle_snitch_callback(_make_cb(not_mod))

    assert not any("Failed to edit message" in r.getMessage() for r in caplog.records)
    sf.clear_in_memory_shadow_mutes(target_id)


@pytest.mark.asyncio
async def test_votemute_triggers_at_three_votes(isolated_test_db):
    """Default votemute quorum is 3 (constant + schema default) and executes on the 3rd vote."""
    db = isolated_test_db
    assert votemute_engine.VOTES_REQUIRED == 3

    async with db.execute("PRAGMA table_info(Votemutes)") as cur:
        cols = {row[1]: row[4] for row in await cur.fetchall()}
    assert cols["required_votes"] == "3"

    board_id = "b"
    target_id = 910001
    post_num = 910101
    now = time.time()
    votemute_engine.active_votemutes.clear()

    await db.execute("INSERT INTO Users (user_id, board_id, status) VALUES (?, ?, 'active')", (target_id, board_id))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, '{}', ?)",
        (post_num, board_id, target_id, now),
    )
    voters = [910010, 910011, 910012]
    for vid in voters:
        await db.execute("INSERT INTO Users (user_id, board_id, status, created_at) VALUES (?, ?, 'active', ?)", (vid, board_id, now - 30 * 86400))
        for i in range(5):
            await db.execute(
                "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, '{}', ?, 0)",
                (board_id, vid, now - 600 - i * 60),
            )
    await db.commit()

    mute_mock = AsyncMock()
    with patch("votemute_engine._apply_unbribable_iron_mute", mute_mock):
        ok1, _, count1, exec1 = await votemute_engine.start_or_add_vote(board_id, target_id, post_num, voters[0])
        assert (ok1, count1, exec1) == (True, 1, False)

        ok2, _, count2, exec2 = await votemute_engine.start_or_add_vote(board_id, target_id, post_num, voters[1])
        assert (ok2, count2, exec2) == (True, 2, False)
        assert mute_mock.call_count == 0

        ok3, msg3, count3, exec3 = await votemute_engine.start_or_add_vote(board_id, target_id, post_num, voters[2])
        assert (ok3, count3, exec3) == (True, 3, True)
        assert "ПОРОГ ДОСТИГНУТ" in msg3

    assert mute_mock.call_count == 1
    async with db.execute(
        "SELECT status, yes_votes, required_votes FROM Votemutes WHERE target_id = ? AND post_num = ?",
        (target_id, post_num),
    ) as cur:
        row = await cur.fetchone()
    assert row == ("executed", 3, 3)
