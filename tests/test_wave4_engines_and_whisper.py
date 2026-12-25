# -*- coding: utf-8 -*-
"""
tests/test_wave4_engines_and_whisper.py — Regression tests for Wave 4 Worker 4 fixes:
1. criminal_syndicate_engine: no duplicate 'fake_pass' alias; resolves cleanly.
2. economy_extension.cmd_heist: target DM send_message runs strictly OUTSIDE db_lock.
3. combat_moderation_engine.compute_extended_mute_expiry: monotonic mute extension.
4. votemute_engine: target cannot self-vote 'no'; negative voter ID rejected; superscript safe.
5. whale_economy_engine.process_daily_wealth_tax: blocked boards don't break active isolation,
   while 0 active boards cannot evade tax.
6. handlers/message_router.trigger_cyberchad_with_rate_limit: outer TTS timeout raised to 25.0s.
7. bank_engine: safe_callback_answer handles expired queries, missing message chat, superscript IDs.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest
import pytest

import bank_engine
import combat_moderation_engine
import common.database
import criminal_syndicate_engine
import economy_extension
import handlers.message_router as message_router
import votemute_engine
import whale_economy_engine


UTC = timezone.utc


def test_criminal_syndicate_fake_pass_alias_resolution():
    assert criminal_syndicate_engine.resolve_darknet_item_id("fake_pass") == "fake_passport"
    assert criminal_syndicate_engine.resolve_darknet_item_id("fake_id") == "fake_ksiva"
    assert criminal_syndicate_engine.resolve_darknet_item_id("ksiva") == "fake_ksiva"


@pytest.mark.asyncio
async def test_economy_extension_heist_sends_dm_outside_db_lock(isolated_test_db):
    db = isolated_test_db
    robber_id = 840001
    target_id = 840002
    board_id = "b"

    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, ?, 500.0, 100, ?)",
        (robber_id, board_id, json.dumps({"knife_gun": True})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, ?, 2000.0, 100, '{}')",
        (target_id, board_id),
    )
    await db.commit()

    lock_probe = asyncio.Lock()
    lock_state_during_dm: list[bool] = []

    async def _fake_send_message(chat_id, text, **kwargs):
        lock_state_during_dm.append(lock_probe.locked())
        return SimpleNamespace(message_id=1)

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=robber_id)
    msg.text = "/ai_heist аккуратно забираю кошелек со стола"
    msg.reply_to_message = SimpleNamespace(message_id=10)
    msg.reply = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock(side_effect=_fake_send_message)

    with (
        patch.object(economy_extension, "db_lock", lock_probe),
        patch.object(economy_extension, "get_pool", new=AsyncMock(return_value=db)),
        patch.object(economy_extension, "get_reply_target", new=AsyncMock(return_value=target_id)),
        patch("common.token_pool.groq_pool.get_token", return_value=None),
        patch.object(economy_extension.random, "uniform", return_value=0.95),
    ):
        await economy_extension.cmd_heist(msg, board_id=board_id)

    assert len(lock_state_during_dm) == 1
    assert lock_state_during_dm[0] is False


def test_compute_extended_mute_expiry_never_shortens_or_unmutes():
    now = 1_800_000_000.0
    existing_long = now + 7200.0

    # Zero / negative / shorter duration must preserve existing longer mute
    assert combat_moderation_engine.compute_extended_mute_expiry(existing_long, 0, now_ts=now) == existing_long
    assert combat_moderation_engine.compute_extended_mute_expiry(existing_long, -600, now_ts=now) == existing_long
    assert combat_moderation_engine.compute_extended_mute_expiry(existing_long, 60, now_ts=now) == existing_long

    # Longer new duration extends cleanly
    assert combat_moderation_engine.compute_extended_mute_expiry(now + 300.0, 900, now_ts=now) == now + 900.0

    # Supports datetime and handles None/NaN safely
    dt_existing = datetime.fromtimestamp(existing_long, tz=UTC)
    assert combat_moderation_engine.compute_extended_mute_expiry(dt_existing, 60, now_ts=now) == existing_long
    assert combat_moderation_engine.compute_extended_mute_expiry(None, 300, now_ts=now) == now + 300.0
    assert combat_moderation_engine.compute_extended_mute_expiry(float("nan"), float("nan"), now_ts=now) == now


@pytest.mark.asyncio
async def test_votemute_blocks_self_no_vote_and_negative_voter_id(isolated_test_db):
    db = isolated_test_db
    votemute_engine.active_votemutes.clear()
    board_id = "b"
    target_id = 840100
    initiator_id = 840101
    post_num = 840500
    now_ts = time.time()

    for idx in range(5):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, '{}', ?, 0)",
            (board_id, initiator_id, now_ts - (idx + 1) * 600),
        )
    await db.commit()

    assert (await votemute_engine.check_voter_eligibility(0, board_id, db=db))[0] is False
    assert (await votemute_engine.check_voter_eligibility(-42, board_id, db=db))[0] is False

    with patch("votemute_engine.get_pool", new=AsyncMock(return_value=db)):
        ok, _, yes_cnt, _ = await votemute_engine.start_or_add_vote(
            board_id=board_id,
            target_id=target_id,
            post_num=post_num,
            voter_id=initiator_id,
            vote_type="yes",
        )
        assert ok is True and yes_cnt == 1

        # Target trying to vote 'no' on own active votemute must be rejected
        ok_self_no, msg_self_no, _, _ = await votemute_engine.start_or_add_vote(
            board_id=board_id,
            target_id=target_id,
            post_num=post_num,
            voter_id=target_id,
            vote_type="no",
        )
        assert ok_self_no is False
        assert "самого себя" in msg_self_no

    async with db.execute(
        "SELECT no_votes FROM Votemutes WHERE board_id = ? AND target_id = ?",
        (board_id, target_id),
    ) as cur:
        assert (await cur.fetchone())[0] == 0

    # Superscript argument must not raise ValueError
    fake_msg = SimpleNamespace(reply_to_message=None, text="/votemute ²", caption=None, chat=SimpleNamespace(id=1))
    resolved_post, resolved_target = await votemute_engine._resolve_target_from_message(fake_msg)
    assert resolved_post is None and resolved_target is None


@pytest.mark.asyncio
async def test_wealth_tax_isolation_ignores_blocked_boards_and_blocks_all_dead_evasion(isolated_test_db):
    db = isolated_test_db
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', 'sex')")
    now = time.time()

    # 1. Active on /b/ with is_isolated=1; blocked on /sex/ with is_isolated=0; dormant -> EXEMPT
    u_active_iso_blocked_other = 840201
    await db.execute(
        "INSERT INTO Users (user_id, board_id, status, balance, is_isolated) VALUES (?, 'b', 'active', 100000.0, 1)",
        (u_active_iso_blocked_other,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, status, balance, is_isolated) VALUES (?, 'sex', 'blocked', 0.0, 0)",
        (u_active_iso_blocked_other,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (840901, 'b', 1, ?, '{}', ?)",
        (u_active_iso_blocked_other, now - 72 * 3600),
    )

    # 2. Zero active boards (only blocked /b/ with is_isolated=1) -> STILL TAXED
    u_only_dead_board = 840202
    await db.execute(
        "INSERT INTO Users (user_id, board_id, status, balance, is_isolated) VALUES (?, 'b', 'blocked', 100000.0, 1)",
        (u_only_dead_board,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (840902, 'b', 1, ?, '{}', ?)",
        (u_only_dead_board, now - 72 * 3600),
    )

    # 3. Partial active isolation (/b/ active=0, /sex/ active=1) -> STILL TAXED
    u_partial_active = 840203
    await db.execute(
        "INSERT INTO Users (user_id, board_id, status, balance, is_isolated) VALUES (?, 'b', 'active', 100000.0, 0)",
        (u_partial_active,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, status, balance, is_isolated) VALUES (?, 'sex', 'active', 0.0, 1)",
        (u_partial_active,),
    )

    await db.commit()

    res = await whale_economy_engine.process_daily_wealth_tax(db)
    taxed_ids = {d["user_id"] for d in res["details"]}

    assert u_active_iso_blocked_other not in taxed_ids
    assert u_only_dead_board in taxed_ids
    assert u_partial_active in taxed_ids
    assert await common.database.get_user_global_balance(db, u_active_iso_blocked_other) == pytest.approx(100000.0, abs=0.01)
    assert await common.database.get_user_global_balance(db, u_only_dead_board) < 100000.0
    assert await common.database.get_user_global_balance(db, u_partial_active) < 100000.0


@pytest.mark.asyncio
async def test_message_router_tts_outer_timeout_is_25s():
    captured_timeouts: list[float | None] = []
    real_wait_for = asyncio.wait_for

    async def _spy_wait_for(coro, timeout=None):
        captured_timeouts.append(timeout)
        return await real_wait_for(coro, timeout=timeout)

    user_id = 840301
    board_id = "b"
    message_router._CYBERCHAD_USER_LAST_DIRECT[(board_id, user_id)] = time.time()
    message_router._CYBERCHAD_USER_LAST_REJECT.pop((board_id, user_id), None)

    fake_db = MagicMock()
    fake_cur = MagicMock()
    fake_cur.fetchone = AsyncMock(return_value=(50, 1))
    fake_cur.close = AsyncMock()
    fake_db.execute = AsyncMock(return_value=fake_cur)

    with (
        patch.object(message_router, "_is_direct_cyberchad_trigger", new=AsyncMock(return_value=True)),
        patch("common.cyberchad_guard.check_cyberchad_abuse_and_suppress", return_value=(True, "cooldown", True)),
        patch("common.db_pool.get_pool", new=AsyncMock(return_value=fake_db)),
        patch(
            "common.bot_helpers._get_user_active_items",
            new=AsyncMock(return_value={"cyberchad_amulet": True, "cyberchad_amulet_enabled": True}),
        ),
        patch.object(message_router, "synthesize_cyberchad_voice_with_meta", new=AsyncMock(return_value=(b"", {}))),
        patch.object(message_router.asyncio, "wait_for", side_effect=_spy_wait_for),
    ):
        res = await message_router.trigger_cyberchad_with_rate_limit(
            bot=MagicMock(),
            board_id=board_id,
            user_id=user_id,
            text="киберчед привет",
            post_num=123,
            stream="ru",
            debounce=False,
        )

    assert res is False
    assert 25.0 in captured_timeouts


@pytest.mark.asyncio
async def test_bank_callbacks_safe_answer_and_missing_message_and_superscript(isolated_test_db):
    def _make_cb(data: str) -> MagicMock:
        expired_exc = TelegramBadRequest(method=MagicMock(), message="Bad Request: query is too old")
        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=840401)
        cb.message = None
        cb.data = data
        cb._answered = False
        cb.answer = AsyncMock(side_effect=expired_exc)
        return cb

    cb_menu = _make_cb("bank_deposit_menu")
    cb_tier = _make_cb("bank_deposit_tier:sych")
    cb_sel = _make_cb("bank_withdraw_sel:²")

    with (
        patch("common.bot_helpers.check_menu_owner", return_value=True),
        patch.object(bank_engine, "get_pool", new=AsyncMock(return_value=isolated_test_db)),
        patch.object(bank_engine, "get_user_global_balance", new=AsyncMock(return_value=1000.0)),
        patch.object(bank_engine, "_render_bank_view", new=AsyncMock()),
    ):
        await bank_engine.cb_bank_deposit_menu(cb_menu, board_id="b", original_user_id=840401)
        await bank_engine.cb_bank_deposit_tier(cb_tier, board_id="b", original_user_id=840401)
        await bank_engine.cb_bank_withdraw_sel(cb_sel, board_id="b", original_user_id=840401)

    assert cb_menu.answer.await_count == 1
    assert cb_tier.answer.await_count == 1
    assert cb_sel.answer.await_count == 1
    assert "Некорректный номер" in cb_sel.answer.await_args.args[0]
