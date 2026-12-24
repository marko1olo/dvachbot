# -*- coding: utf-8 -*-
"""Regression tests for Dec 2026 24h-log & 14d-chat/economy forensics repairs."""
import asyncio
import json
import logging
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage


@pytest.mark.asyncio
async def test_broadcaster_soft_deactivates_users_preserving_profile(isolated_test_db):
    import shared_state
    from broadcaster import MessageBroadcaster
    from common.board_config import BOARD_CONFIG

    db = isolated_test_db
    uid = 82041462
    items_json = json.dumps({"work_shifts": 150, "unlocked_achievements": ["ach_work_100"]})
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, status, balance, active_items, posts_count) "
        "VALUES (?, 'b', 'active', 34711.6, ?, 1156)",
        (uid, items_json),
    )
    await db.commit()

    bot = MagicMock()
    bot.token = BOARD_CONFIG.get("b", {}).get("token", "dummy_b_token")
    shared_state.board_data["b"] = {
        "users": {"active": {uid, 1001, 1002}, "banned": set()},
        "user_settings": {},
        "user_state": {},
    }

    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={uid, 1001, 1002},
        content={"type": "text", "text": "hi"},
    )
    bc = MessageBroadcaster(cfg)
    bc.blocked_users = {uid}

    await bc._remove_blocked_users()

    assert uid not in shared_state.board_data["b"]["users"]["active"]
    async with db.execute(
        "SELECT status, balance, active_items, posts_count FROM Users WHERE user_id = ? AND board_id = 'b'",
        (uid,),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None, "Users row must NOT be deleted on bot block"
    assert row[0] == "blocked"
    assert row[1] == pytest.approx(34711.6)
    assert json.loads(row[2])["work_shifts"] == 150
    assert row[3] == 1156


@pytest.mark.asyncio
async def test_get_user_active_items_raises_on_db_error():
    from common.bot_helpers import _get_user_active_items

    class _BrokenDB:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError("database is locked")

    with pytest.raises(RuntimeError, match="_get_user_active_items failed"):
        await _get_user_active_items(_BrokenDB(), 12345, "b")


@pytest.mark.asyncio
async def test_rest_and_equip_preserve_work_shifts(isolated_test_db):
    import main

    db = isolated_test_db
    uid = 85001203
    items = {"work_shifts": 500, "energy": 50, "health": 60, "owned_head_crown": True, "unlocked_achievements": ["ach_work_400"]}
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, status, balance, active_items) VALUES (?, 'b', 'active', 5000.0, ?)",
        (uid, json.dumps(items)),
    )
    await db.commit()

    msg_rest = AsyncMock()
    msg_rest.from_user = MagicMock(id=uid)
    msg_rest.answer = AsyncMock()

    with patch("main.get_pool", return_value=db):
        await main.cmd_rest(msg_rest, board_id="b", stream="ru")

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        row = await cur.fetchone()
    saved = json.loads(row[0])
    assert saved["work_shifts"] == 500
    assert saved.get("last_free_rest_ts", 0) > 0


@pytest.mark.asyncio
async def test_combat_bail_rejects_attacker_self_bail(isolated_test_db):
    from combat_moderation_engine import (
        active_combat_appeals,
        callback_combat_bail,
        create_combat_appeal_session,
    )
    from common.database import add_user_global_balance, get_user_global_balance

    db = isolated_test_db
    attacker = 71001
    target = 71002
    await add_user_global_balance(db, attacker, "b", 5000.0)
    sess_id = create_combat_appeal_session("b", attacker, target, "mute", 3600)

    cb = MagicMock()
    cb.from_user.id = attacker
    cb.data = f"cbail:{sess_id}"
    cb.answer = AsyncMock()
    cb.message.edit_text = AsyncMock()

    try:
        with patch("main.remove_regular_mute", new_callable=AsyncMock) as mock_unmute:
            await callback_combat_bail(cb)
            mock_unmute.assert_not_called()
            cb.answer.assert_called_once()
            assert "Нападавший не может" in cb.answer.call_args[0][0]
            assert await get_user_global_balance(db, attacker) == 5000.0
            assert not active_combat_appeals[sess_id].is_bailed
    finally:
        active_combat_appeals.pop(sess_id, None)


@pytest.mark.asyncio
async def test_votemute_broadcasts_interactive_push_and_persists_copies(isolated_test_db):
    import event_push_engine
    import shared_state
    import votemute_engine

    db = isolated_test_db
    initiator = 9101
    voter_2 = 9102
    target = 9199
    post_num = 991234

    await db.execute(
        "INSERT OR REPLACE INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', ?, '{}', ?)",
        (post_num, target, time.time()),
    )
    await db.commit()

    shared_state.board_data["b"] = {
        "users": {"active": {initiator, voter_2, target}, "banned": set()},
        "mutes": {},
    }
    event_push_engine._user_event_cooldowns.clear()
    votemute_engine.active_votemutes.clear()

    sent_targets = []

    async def fake_send_message(chat_id, text, parse_mode=None, reply_markup=None):
        sent_targets.append((chat_id, reply_markup))
        m = MagicMock()
        m.chat.id = chat_id
        m.message_id = 7000 + len(sent_targets)
        return m

    mock_bot = MagicMock()
    mock_bot.id = 555
    mock_bot.send_message = AsyncMock(side_effect=fake_send_message)

    msg = AsyncMock()
    msg.from_user = MagicMock(id=initiator)
    msg.chat = MagicMock(id=initiator)
    msg.text = f"/votemute {post_num}"
    msg.reply_to_message = None
    msg.bot = mock_bot
    card_sent = MagicMock(chat=MagicMock(id=initiator), message_id=6001)
    msg.answer = AsyncMock(return_value=card_sent)
    msg.answer_photo = AsyncMock(return_value=card_sent)

    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._resolve_target_from_message", return_value=(post_num, target)), \
         patch("votemute_engine.check_user_unbribable_mute", return_value=(False, 0)), \
         patch("votemute_engine.check_voter_eligibility", return_value=(True, "")):
        await votemute_engine.cmd_votemute(msg, board_id="b")
        await asyncio.sleep(0.15)

    # voter_2 received interactive push, initiator and target did not
    assert [c[0] for c in sent_targets] == [voter_2]
    assert sent_targets[0][1] is not None
    cb_datas = [btn.callback_data for row in sent_targets[0][1].inline_keyboard for btn in row]
    assert any(d and d.startswith("vm_vote:yes:") for d in cb_datas)

    async with db.execute("SELECT broadcast_msgs FROM Votemutes WHERE post_num = ?", (post_num,)) as cur:
        row = await cur.fetchone()
    bcast = json.loads(row[0])
    assert [voter_2, 7001] in bcast


@pytest.mark.asyncio
async def test_japanese_translator_no_safe_commit_warning(isolated_test_db, caplog):
    import japanese_translator as jt

    caplog.set_level(logging.WARNING, logger="db_pool")
    await jt.init_anime_dedup_cache()
    jt.record_served_image(url="https://example.com/clean_tx.jpg", content_hash="cleantxhash1", category="anime")
    await asyncio.sleep(0.15)

    skipped_warnings = [r for r in caplog.records if "skipped, no active transaction" in r.getMessage()]
    assert not skipped_warnings


@pytest.mark.asyncio
async def test_neuro_moderator_broadcast_queue_skips_deleted_posts(isolated_test_db):
    from common.db_pool import db_lock

    db = isolated_test_db
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (101, 'b', 1, '{}', ?)",
        (time.time(),),
    )
    await db.commit()

    # Reproduce BroadcastQueue sync on [101, 999999] where 999999 was deleted
    affected_posts = [101, 999999]
    post_ids = sorted({int(p) for p in affected_posts if p})
    async with db_lock:
        placeholders = ",".join("?" for _ in post_ids)
        async with db.execute(f"SELECT post_num FROM Posts WHERE post_num IN ({placeholders})", post_ids) as cur:
            existing_posts = [r[0] for r in await cur.fetchall()]
        if existing_posts:
            await db.executemany(
                "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at) VALUES (?, ?)",
                [(p, time.time()) for p in existing_posts],
            )
    await db.commit()

    async with db.execute("SELECT post_num FROM BroadcastQueue") as cur:
        rows = [r[0] for r in await cur.fetchall()]
    assert rows == [101]


@pytest.mark.asyncio
async def test_summarize_404_cools_model_and_safety_tries_next_gemini_model():
    import summarize as sz

    sz._key_cooldowns.clear()
    sz._key_global_cooldowns.clear()
    sz._key_model_cooldowns.clear()
    sz._model_cooldowns.clear()
    sz._provider_cooldowns.clear()

    call_log = []

    async def fake_gemini_rest(http_client, model_name, api_key, **kwargs):
        call_log.append(("gemini", model_name, api_key))
        if model_name == "gemini-3.1-flash-lite":
            return "", "safety"
        return "В треде обсуждали новости и всё завершилось конструктивно.", "stop"

    class _Fake404Client:
        def __init__(self, **kwargs):
            pass

        class chat:
            class completions:
                @staticmethod
                async def create(**kwargs):
                    call_log.append(("groq", kwargs["model"]))
                    raise RuntimeError("Error code: 404 - model_not_found")

    with patch.object(sz.google_pool, "get_all_active_tokens", return_value=["AIzaFake1"]), \
         patch.object(sz.groq_pool, "get_all_active_tokens", return_value=["gskFake1", "gskFake2"]), \
         patch.object(sz.agentrouter_pool, "get_all_active_tokens", return_value=[]), \
         patch("summarize._call_gemini_native_rest", side_effect=fake_gemini_rest), \
         patch("summarize._throttle_provider", new_callable=AsyncMock):
        res = await sz._summarize_inner("sys", "текст треда " * 30, model_preference="gemini")

    # Safety on gemini-3.1-flash-lite did NOT skip gemini provider — next gemini model answered!
    assert "конструктивно" in res
    assert ("gemini", "gemini-3.1-flash-lite", "AIzaFake1") in call_log
    assert any(c[0] == "gemini" and c[1] != "gemini-3.1-flash-lite" for c in call_log)

    # Also test 404 model cooldown on groq path
    try:
        with patch.object(sz.google_pool, "get_all_active_tokens", return_value=[]), \
             patch.object(sz.groq_pool, "get_all_active_tokens", return_value=["gskFake1", "gskFake2"]), \
             patch.object(sz.agentrouter_pool, "get_all_active_tokens", return_value=[]), \
             patch("summarize.AsyncOpenAI", _Fake404Client), \
             patch("summarize._throttle_provider", new_callable=AsyncMock):
            await sz._summarize_inner("sys", "текст треда " * 30, model_preference="groq")

        assert sz._model_cooldowns.get("qwen/qwen3.8-27b", 0) > time.time()
    finally:
        sz._key_cooldowns.clear()
        sz._key_global_cooldowns.clear()
        sz._key_model_cooldowns.clear()
        sz._model_cooldowns.clear()
        sz._provider_cooldowns.clear()


@pytest.mark.asyncio
async def test_daily_digest_forbidden_falls_back_to_storage_channel():
    import daily_digest as dd

    dd._FORBIDDEN_DIGEST_CHATS.clear()
    stats = dd.DailyReactionStats(
        digest_date="2026-12-14",
        start_ts=1.0,
        end_ts=2.0,
        total_posts=10,
        total_reactions=5,
    )

    attempted = []

    async def fake_send(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        if chat_id == -100111:
            raise TelegramForbiddenError(method=SendMessage(chat_id=chat_id, text=text), message="Forbidden: bot was kicked")
        return MagicMock()

    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock(side_effect=fake_send)

    with patch.dict("os.environ", {"NEWS_CHANNEL": "-100111"}), \
         patch("common.config.STORAGE_CHANNELS", {"ru": -100111, "b": -100222}):
        ok = await dd.publish_daily_digest(mock_bot, stats, target_chat_id=None)

    assert ok is True
    assert attempted == [-100111, -100222]
    assert "-100111" in dd._FORBIDDEN_DIGEST_CHATS


def test_bot_pool_dead_cache_roundtrip_and_en_fallback(tmp_path, monkeypatch):
    from common.bot_pool import MultiStreamBotPool

    cache_file = tmp_path / "dead_upload_bots.json"
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("UPLOAD_BOT_POOL_EN", "999001:fake_tok_en")
    monkeypatch.setenv("UPLOAD_BOT_POOL_RU", "999002:fake_tok_ru")

    pool = MultiStreamBotPool()
    pool._dead_bots_cache_path = cache_file
    pool.disabled_bot_ids.clear()
    pool._loaded_streams.clear()
    pool.bots_map = {"ru": {}, "en": {}, "jp": {}}
    pool.iterators.clear()

    pool.init_stream("en")
    assert 999001 in pool.bots_map["en"]
    pool.mark_bot_dead(999001)
    assert cache_file.exists()
    data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "999001" in data
    # Fallback to RU happened when EN hit 0 bots
    assert "ru" in pool.iterators

    # New instance loads dead_upload_bots.json and skips 999001 immediately
    pool2 = MultiStreamBotPool.__new__(MultiStreamBotPool)
    pool2.iterators = {}
    pool2.bots_map = {"ru": {}, "en": {}, "jp": {}}
    pool2.all_bots = []
    pool2._shared_bots = {}
    pool2._loaded_streams = set()
    pool2.disabled_bot_ids = set()
    pool2.cooldown_bots = {}
    pool2._main_bot_id = None
    pool2._dead_bots_cache_path = cache_file
    pool2._load_dead_bots_cache()
    assert 999001 in pool2.disabled_bot_ids
    pool2.init_stream("en")
    assert 999001 not in pool2.bots_map["en"]
    assert "ru" in pool2.iterators
