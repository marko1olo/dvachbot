# -*- coding: utf-8 -*-
"""
Targeted regression tests for Wave 6 Worker 4 fixes:
1. site_tgach/rss.py: hides is_shadow=1 & is_archived=1 posts/threads, matches idx_posts_num_text.
2. votemute_engine.py: callback_menu_votemute answers spinner on success path, html.escape(msg),
   spawn_task used everywhere, _apply_unbribable_iron_mute spawned strictly post-commit.
3. news_channel_publisher.py: failed send does not set forwarded_to_best, in-flight dedup,
   TelegramRetryAfter bounded retry, HTML parse error fallback keeps resolved media_src & type,
   media_group animation uses add_video, voice/video_note/sticker preserve media, HTML escaping.
4. daily_digest.py: NEWS_CHANNEL_ID > BEST_CHANNEL_ID > NEWS_CHANNEL priority.
5. anchor_bot.py: failed fire_anchor_post preserves counter/cooldown/hourly cap & clears in-flight;
   generate_anchor_reply runs clean_ai_thinking before len(reply) < 5 check.
6. admin_manager.py: cmd_wipe has no pre-confirm mute & uses isascii/isdecimal, cmd_del does not
   decrement janitor quota on failed delete, cmd_reactions EN/JP/RU usage text, process_admin_menu
   syncs lockdown across all boards, single archive_admin_router registration.
7. ai_manager.py: extract_music_metadata duration rejects non-ASCII Unicode digits.
"""

from __future__ import annotations

import json
import sys
import time
import types
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendMessage, SendVideo

# Ensure real site_tgach.rss if another test left a mock module behind
for _key in [k for k in sys.modules if k.startswith("site_tgach")]:
    _mod = sys.modules[_key]
    if isinstance(_mod, types.ModuleType) and getattr(_mod, "__spec__", None) is None:
        del sys.modules[_key]

import admin_manager
import ai_manager
import anchor_bot
import daily_digest
import news_channel_publisher
import shared_state
import site_tgach.rss as rss_module
import votemute_engine


# ---------------------------------------------------------------------------
# 1. site_tgach/rss.py
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rss_hides_shadow_posts_and_archived_threads(isolated_test_db):
    db = isolated_test_db
    now = time.time()

    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'Бред')"
    )
    # Visible OP post in active thread
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived, last_updated_at) "
        "VALUES ('1001', 'b', 10, 'Visible', ?, 0, ?)",
        (now, now),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) "
        "VALUES (1001, 'b', 10, ?, ?, 0)",
        (now, json.dumps({"text": "Visible thread text"})),
    )
    # Shadow OP post in active thread (MUST be hidden)
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived, last_updated_at) "
        "VALUES ('1002', 'b', 11, 'Shadow', ?, 0, ?)",
        (now + 1, now + 1),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) "
        "VALUES (1002, 'b', 11, ?, ?, 1)",
        (now + 1, json.dumps({"text": "SECRET_SHADOW_LEAK"})),
    )
    # Visible OP post in archived thread (MUST be hidden)
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, op_id, title, created_at, is_archived, last_updated_at) "
        "VALUES ('1003', 'b', 12, 'Archived', ?, 1, ?)",
        (now + 2, now + 2),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) "
        "VALUES (1003, 'b', 12, ?, ?, 0)",
        (now + 2, json.dumps({"text": "SECRET_ARCHIVED_LEAK"})),
    )
    await db.commit()

    req = MagicMock()
    req.base_url = "https://tgach.top/"
    with patch.object(rss_module, "BOARD_CONFIG", {"b": {"name": "Бред"}}), \
         patch.object(rss_module, "get_pool", AsyncMock(return_value=db)):
        resp = await rss_module.generate_rss("b", req)

    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    root = ET.fromstring(body)
    titles = [el.text for el in root.findall("./channel/item/title")]
    assert len(titles) == 1
    assert "#1001 Visible thread text" in titles[0]
    assert "SECRET_SHADOW_LEAK" not in body
    assert "SECRET_ARCHIVED_LEAK" not in body

    # Verify query plan works with schema indexes
    async with db.execute(
        """EXPLAIN QUERY PLAN
           SELECT p.post_num, p.content, p.timestamp
           FROM Posts p
           JOIN Threads t ON t.thread_id = CAST(p.post_num AS TEXT)
           WHERE p.board_id = ?
             AND COALESCE(p.is_shadow, 0) = 0
             AND COALESCE(t.is_archived, 0) = 0
           ORDER BY p.timestamp DESC LIMIT 20""",
        ("b",),
    ) as cur:
        plan_rows = await cur.fetchall()
    assert plan_rows


# ---------------------------------------------------------------------------
# 2. votemute_engine.py
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_votemute_callback_menu_answers_on_normal_path():
    cb = MagicMock()
    cb.message = MagicMock()
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()

    with patch.object(votemute_engine, "safe_callback_answer", new_callable=AsyncMock) as mock_ans:
        await votemute_engine.callback_menu_votemute(cb)

    cb.message.edit_text.assert_awaited_once()
    mock_ans.assert_awaited_once_with(cb)


@pytest.mark.asyncio
async def test_votemute_cmd_escapes_html_in_status_msg(isolated_test_db):
    msg = MagicMock()
    msg.from_user = MagicMock(id=5001)
    msg.chat = MagicMock(id=-100999)
    msg.text = "/votemute 777"
    msg.caption = None
    msg.reply_to_message = None
    msg.bot = MagicMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    def _close_coro(coro, name=None):
        if hasattr(coro, "close"):
            coro.close()
        return MagicMock()

    evil_reason = "<script>&bad_tag"
    with patch.object(votemute_engine, "_check_public_and_shadow_mute", AsyncMock(return_value=(False, False))), \
         patch.object(votemute_engine, "_resolve_target_from_message", AsyncMock(return_value=(777, 9001))), \
         patch.object(votemute_engine, "check_voter_eligibility", AsyncMock(return_value=(True, ""))), \
         patch.object(votemute_engine, "check_user_unbribable_mute", AsyncMock(return_value=(False, 0))), \
         patch.object(votemute_engine, "get_active_votemute_for_target", AsyncMock(return_value={"post_num": 777})), \
         patch.object(votemute_engine, "start_or_add_vote", AsyncMock(return_value=(False, evil_reason, 1, False))), \
         patch("common.task_manager.spawn_task", side_effect=_close_coro):
        await votemute_engine.cmd_votemute(msg, board_id="b")

    sent_html = msg.answer.call_args[0][0]
    assert "&lt;script&gt;&amp;bad_tag" in sent_html
    assert "<script>" not in sent_html


@pytest.mark.asyncio
async def test_votemute_iron_mute_spawned_strictly_after_commit(isolated_test_db):
    db = isolated_test_db
    await votemute_engine.ensure_votemute_tables(db)
    votemute_engine.active_votemutes.clear()

    target_id = 88001
    post_num = 55001
    tx_events: list[str] = []
    old_created = time.time() - 30 * 86400
    for idx in range(votemute_engine.VOTES_REQUIRED):
        await db.execute(
            "INSERT OR REPLACE INTO Users (user_id, board_id, status, created_at) VALUES (?, 'b', 'active', ?)",
            (61000 + idx, old_created),
        )
    await db.commit()

    orig_tx = votemute_engine.db_transaction

    class _TrackingTx:
        def __init__(self, conn):
            self._inner = orig_tx(conn)

        async def __aenter__(self):
            tx_events.append("tx_enter")
            return await self._inner.__aenter__()

        async def __aexit__(self, exc_type, exc, tb):
            res = await self._inner.__aexit__(exc_type, exc, tb)
            tx_events.append("tx_exit")
            return res

    iron_mute_coros: list = []
    sweep_coros: list = []

    def fake_spawn(coro, name=None):
        cname = getattr(getattr(coro, "cr_code", None), "co_name", "")
        if cname == "_apply_unbribable_iron_mute":
            tx_events.append("spawn_iron_mute")
            iron_mute_coros.append(coro)
        elif cname == "sweep_expired_votemutes":
            sweep_coros.append(coro)
        coro.close()
        return MagicMock()

    with patch.object(votemute_engine, "db_transaction", _TrackingTx), \
         patch.object(votemute_engine, "spawn_task", side_effect=fake_spawn):
        for idx in range(votemute_engine.VOTES_REQUIRED):
            res = await votemute_engine.start_or_add_vote(
                board_id="b",
                target_id=target_id,
                post_num=post_num,
                voter_id=61000 + idx,
                bot=MagicMock(),
                vote_type="yes",
                check_eligibility=False,
            )

    assert res.is_executed is True
    assert len(iron_mute_coros) == 1
    assert len(sweep_coros) == votemute_engine.VOTES_REQUIRED
    assert tx_events[-2:] == ["tx_exit", "spawn_iron_mute"]

    # DB row must be committed as 'executed'
    async with db.execute(
        "SELECT status FROM Votemutes WHERE vote_id = ?",
        (votemute_engine.generate_votemute_key(target_id, post_num),),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] == "executed"


# ---------------------------------------------------------------------------
# 3. news_channel_publisher.py
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_news_publish_to_best_failed_send_does_not_mark_forwarded():
    news_channel_publisher._IN_FLIGHT_BEST_POSTS.clear()
    mock_bot = AsyncMock()
    mock_bot.get_me = AsyncMock(return_value=MagicMock(username="tgach_bot"))

    post_data = {"content": {"type": "text", "text": "Hello"}}
    with patch.object(news_channel_publisher, "get_target_channels", return_value=(-100200, -100200)), \
         patch.object(news_channel_publisher, "send_channel_content", AsyncMock(return_value=None)):
        ok = await news_channel_publisher.publish_to_best_channel(mock_bot, "b", 4242, post_data, 5)

    assert ok is False
    assert not post_data.get("forwarded_to_best")
    assert not post_data["content"].get("forwarded_to_best")
    assert 4242 not in news_channel_publisher._IN_FLIGHT_BEST_POSTS

    # Retry succeeds and marks both flags
    with patch.object(news_channel_publisher, "get_target_channels", return_value=(-100200, -100200)), \
         patch.object(news_channel_publisher, "send_channel_content", AsyncMock(return_value=991)), \
         patch.object(news_channel_publisher, "add_channel_copy", AsyncMock()), \
         patch.object(news_channel_publisher, "update_post_content", AsyncMock()):
        ok2 = await news_channel_publisher.publish_to_best_channel(mock_bot, "b", 4242, post_data, 5)

    assert ok2 is True
    assert post_data["forwarded_to_best"] is True
    assert post_data["content"]["forwarded_to_best"] is True


@pytest.mark.asyncio
async def test_news_send_channel_content_retry_after_and_html_fallback_preserves_media():
    mock_bot = AsyncMock()
    resolved_src = "https://cdn.example.com/resolved.mp4"

    # 1. HTML parse error on video must retry send_video with resolved media_src (NOT raw file_id or send_message)
    mock_bot.send_video = AsyncMock(side_effect=[
        TelegramBadRequest(method=SendVideo(chat_id=-1001, video=resolved_src), message="can't parse entities"),
        MagicMock(message_id=701),
    ])
    mock_bot.send_message = AsyncMock()

    with patch.object(news_channel_publisher, "_resolve_channel_media_source", AsyncMock(return_value=resolved_src)):
        mid = await news_channel_publisher.send_channel_content(
            mock_bot,
            -1001,
            {"type": "video", "file_id": "RAW_FILE_ID"},
            "<b>Broken",
            "body",
        )

    assert mid == 701
    assert mock_bot.send_video.await_count == 2
    assert mock_bot.send_video.call_args_list[1].kwargs["video"] == resolved_src
    assert "parse_mode" not in mock_bot.send_video.call_args_list[1].kwargs
    mock_bot.send_message.assert_not_called()

    # 2. TelegramRetryAfter sleeps bounded (<=5s) and retries once
    mock_bot.send_message = AsyncMock(side_effect=[
        TelegramRetryAfter(method=SendMessage(chat_id=-1001, text="x"), message="Flood control", retry_after=99),
        MagicMock(message_id=702),
    ])
    with patch("news_channel_publisher.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        mid2 = await news_channel_publisher.send_channel_content(
            mock_bot, -1001, {"type": "text"}, "Hi", "There"
        )
    assert mid2 == 702
    assert mock_sleep.await_count == 1
    assert mock_sleep.call_args[0][0] <= 5.0


@pytest.mark.asyncio
async def test_news_media_group_animation_and_single_voice_video_note_sticker():
    mock_bot = AsyncMock()
    mock_bot.send_media_group = AsyncMock(return_value=[MagicMock(message_id=801)])
    mock_bot.send_voice = AsyncMock(return_value=MagicMock(message_id=802))
    mock_bot.send_video_note = AsyncMock(return_value=MagicMock(message_id=803))
    mock_bot.send_sticker = AsyncMock(return_value=MagicMock(message_id=804))
    mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=805))

    with patch.object(news_channel_publisher, "_resolve_channel_media_source", AsyncMock(side_effect=lambda _b, fid, _c: f"res_{fid}")):
        mid_mg = await news_channel_publisher.send_channel_content(
            mock_bot,
            -1001,
            {"type": "media_group", "media": [{"type": "animation", "file_id": "gif1"}, {"type": "photo", "file_id": "ph1"}]},
            "Cap",
        )
        assert mid_mg == 801
        sent_media = mock_bot.send_media_group.call_args.kwargs["media"]
        assert sent_media[0].type == "video"
        assert sent_media[0].media == "res_gif1"
        assert sent_media[1].type == "photo"

        assert await news_channel_publisher.send_channel_content(
            mock_bot, -1001, {"type": "voice", "file_id": "v1"}, "Voice"
        ) == 802
        assert mock_bot.send_voice.call_args.kwargs["voice"] == "res_v1"

        assert await news_channel_publisher.send_channel_content(
            mock_bot, -1001, {"type": "video_note", "file_id": "vn1"}, "Circle"
        ) == 803
        assert mock_bot.send_video_note.call_args.kwargs["video_note"] == "res_vn1"

        assert await news_channel_publisher.send_channel_content(
            mock_bot, -1001, {"type": "sticker", "file_id": "st1"}, "Sticker"
        ) == 804
        assert mock_bot.send_sticker.call_args.kwargs["sticker"] == "res_st1"


@pytest.mark.asyncio
async def test_news_html_escaping_in_dynamic_fields():
    mock_bot = AsyncMock()
    mock_bot.get_me = AsyncMock(return_value=MagicMock(username="tgach_bot"))
    mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=900))

    with patch.object(news_channel_publisher, "get_target_channels", return_value=(-100200, -100200)):
        await news_channel_publisher.publish_casino_jackpot_news(
            mock_bot, 1, "<evil_game>&x", 1000, 500000, 500.0, symbols="<sym>&1"
        )
        t_casino = mock_bot.send_message.call_args.kwargs["text"]
        assert "&lt;evil_game&gt;&amp;x" in t_casino
        assert "&lt;sym&gt;&amp;1" in t_casino

        await news_channel_publisher.publish_oligarch_raid_news(
            mock_bot, 1, 100000, 500000, 400000, reason="<b>raid</b>&tax"
        )
        t_raid = mock_bot.send_message.call_args.kwargs["text"]
        assert "&lt;b&gt;raid&lt;/b&gt;&amp;tax" in t_raid

        await news_channel_publisher.publish_whale_safe_rare_drop(
            mock_bot, 1, "<tier>", "<item>&", 70000, desc="<desc>&"
        )
        t_whale = mock_bot.send_message.call_args.kwargs["text"]
        assert "&lt;tier&gt;" in t_whale
        assert "&lt;item&gt;&amp;" in t_whale
        assert "&lt;desc&gt;&amp;" in t_whale


# ---------------------------------------------------------------------------
# 4. daily_digest.py
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_daily_digest_channel_env_priority():
    daily_digest._FORBIDDEN_DIGEST_CHATS.clear()
    stats = daily_digest.DailyReactionStats(
        digest_date="2026-12-25",
        start_ts=1.0,
        end_ts=2.0,
        total_posts=3,
        total_reactions=5,
    )
    attempted = []

    async def fake_send(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        return MagicMock()

    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock(side_effect=fake_send)

    with patch.dict(
        "os.environ",
        {"NEWS_CHANNEL_ID": "-100999", "BEST_CHANNEL_ID": "-100888", "NEWS_CHANNEL": "-100777"},
        clear=False,
    ), patch("common.config.STORAGE_CHANNELS", {}):
        ok = await daily_digest.publish_daily_digest(mock_bot, stats, target_chat_id=None)

    assert ok is True
    assert attempted == [-100999]


# ---------------------------------------------------------------------------
# 5. anchor_bot.py
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_anchor_failed_post_does_not_burn_counter_or_cooldown():
    b = "_wave6_anchor_test"
    anchor_bot._msg_counter.pop(b, None)
    initial_last_ts = time.time() - anchor_bot.MIN_INTERVAL_SEC - 10.0
    anchor_bot._last_anchor_ts[b] = initial_last_ts
    anchor_bot._hourly_count.pop(b, None)
    anchor_bot._in_flight_ts.pop(b, None)

    for _ in range(anchor_bot.MSG_INTERVAL - 1):
        assert anchor_bot.anchor_tick(b) is False
    assert anchor_bot.anchor_tick(b) is True
    # Concurrent duplicate blocked while in-flight
    assert anchor_bot.anchor_tick(b) is False

    # Failed TTS must NOT reset counter, cooldown, or hourly cap
    with patch("anchor_bot.generate_anchor_reply", AsyncMock(return_value="Базированный ответ")), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(side_effect=TimeoutError("tts down"))):
        ok = await anchor_bot.fire_anchor_post(MagicMock(), b, "ru", ["контекст"])

    assert ok is False
    assert anchor_bot._msg_counter[b] >= anchor_bot.MSG_INTERVAL
    assert anchor_bot._last_anchor_ts[b] == initial_last_ts
    assert len(anchor_bot._hourly_count[b]) == 0
    assert b not in anchor_bot._in_flight_ts

    # Transient TTS failure triggers short 60s error backoff (never 480s smart-silence);
    # once 60s elapses, next tick retries immediately without burning counter/cooldown.
    assert anchor_bot.anchor_tick(b) is False
    assert anchor_bot._last_silence_backoff_sec.get(b) == anchor_bot.TTS_ERROR_BACKOFF_SEC
    anchor_bot._last_silence_backoff_ts[b] = time.time() - anchor_bot.TTS_ERROR_BACKOFF_SEC - 1.0
    assert anchor_bot.anchor_tick(b) is True

    # Successful post commits reset, cooldown, and hourly cap
    with patch("anchor_bot.generate_anchor_reply", AsyncMock(return_value="Базированный ответ")), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"OggS" * 10, {}))), \
         patch("common.bot_helpers.process_new_post", AsyncMock()):
        ok2 = await anchor_bot.fire_anchor_post(MagicMock(), b, "ru", ["контекст"])

    assert ok2 is True
    assert anchor_bot._msg_counter[b] == 0
    assert anchor_bot._last_anchor_ts[b] > initial_last_ts
    assert len(anchor_bot._hourly_count[b]) == 1


@pytest.mark.asyncio
async def test_anchor_generate_reply_cleans_thinking_before_length_check():
    raw_short_after_clean = "<think>long reasoning about the thread context here</think>ok"
    with patch("summarize.summarize_text_with_hf", AsyncMock(side_effect=[raw_short_after_clean, raw_short_after_clean])):
        reply = await anchor_bot.generate_anchor_reply(["нытьё"])

    assert reply in anchor_bot.ANCHOR_FALLBACK_ROASTS


# ---------------------------------------------------------------------------
# 6. admin_manager.py
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_admin_cmd_wipe_does_not_shadowmute_before_confirm(isolated_test_db):
    db = isolated_test_db
    target_id = 777001
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) "
        "VALUES (987654, 'b', ?, ?, '{}')",
        (target_id, time.time()),
    )
    await db.commit()

    msg = MagicMock()
    msg.from_user = MagicMock(id=1)
    msg.text = "/wipe 987654"
    msg.caption = None
    msg.reply_to_message = None
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    with patch.object(admin_manager, "is_admin", return_value=True):
        await admin_manager.cmd_wipe(msg, board_id="b")

    async with db.execute(
        "SELECT COUNT(*) FROM Mutes WHERE user_id = ? AND board_id = 'b' AND mute_type = 'shadow'",
        (target_id,),
    ) as cur:
        cnt = (await cur.fetchone())[0]
    assert cnt == 0
    prompt_text = msg.answer.call_args[0][0]
    assert "уже выдан" not in prompt_text.lower()

    # Non-ASCII Unicode digit '²' must be rejected cleanly
    msg2 = MagicMock()
    msg2.from_user = MagicMock(id=1)
    msg2.text = "/wipe ²"
    msg2.caption = None
    msg2.reply_to_message = None
    msg2.answer = AsyncMock()
    with patch.object(admin_manager, "is_admin", return_value=True):
        await admin_manager.cmd_wipe(msg2, board_id="b")
    assert "Invalid" in msg2.answer.call_args[0][0]

    # Callback wipe rejects non-ASCII digit
    cb = MagicMock()
    cb.from_user = MagicMock(id=1)
    cb.data = "admin_action:wipe:123:b:²"
    cb.answer = AsyncMock()
    with patch.object(admin_manager, "is_admin", return_value=True):
        await admin_manager.on_admin_action(cb)
    assert "не указано" in cb.answer.call_args[0][0]


@pytest.mark.asyncio
async def test_admin_cmd_del_janitor_only_decrements_after_success(isolated_test_db):
    db = isolated_test_db
    janitor_id = 666001
    board_id = "b"
    initial_items = {
        "janitor_until": time.time() + 3600,
        "janitor_deletes_left": 3,
        "janitor_del_history": [],
    }
    await db.execute(
        "INSERT INTO Users (user_id, board_id, active_items) VALUES (?, ?, ?)",
        (janitor_id, board_id, json.dumps(initial_items)),
    )
    await db.commit()

    msg = MagicMock()
    msg.from_user = MagicMock(id=janitor_id)
    msg.chat = MagicMock(id=janitor_id)
    msg.reply_to_message = MagicMock(message_id=42)
    msg.bot = MagicMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    with patch.object(admin_manager, "is_admin", return_value=False), \
         patch.object(admin_manager, "get_pool", AsyncMock(return_value=db)), \
         patch.object(admin_manager, "get_post_info_by_copy", AsyncMock(return_value=(12345, board_id))), \
         patch.object(admin_manager, "delete_single_post", AsyncMock(return_value=0)), \
         patch.object(admin_manager, "log_global_event", AsyncMock()):
        await admin_manager.cmd_del(msg, board_id=board_id)

    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
        (janitor_id, board_id),
    ) as cur:
        saved = json.loads((await cur.fetchone())[0])
    assert saved["janitor_deletes_left"] == 3

    with patch.object(admin_manager, "is_admin", return_value=False), \
         patch.object(admin_manager, "get_pool", AsyncMock(return_value=db)), \
         patch.object(admin_manager, "get_post_info_by_copy", AsyncMock(return_value=(12345, board_id))), \
         patch.object(admin_manager, "delete_single_post", AsyncMock(return_value=2)), \
         patch.object(admin_manager, "log_global_event", AsyncMock()):
        await admin_manager.cmd_del(msg, board_id=board_id)

    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
        (janitor_id, board_id),
    ) as cur:
        saved2 = json.loads((await cur.fetchone())[0])
    assert saved2["janitor_deletes_left"] == 2


@pytest.mark.asyncio
async def test_admin_cmd_reactions_usage_and_lockdown_sync_and_single_router():
    # EN usage text must reference /reactions, not /sdel
    msg = MagicMock()
    msg.from_user = MagicMock(id=1)
    msg.reply_to_message = None
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()

    with patch.object(admin_manager, "is_admin", return_value=True), \
         patch.object(admin_manager, "ENABLE_MULTILANG", True):
        await admin_manager.cmd_reactions(msg, board_id="b", stream="en")

    assert "/reactions" in msg.answer.call_args[0][0]
    assert "/sdel" not in msg.answer.call_args[0][0]

    # Lockdown toggle must sync across all loaded boards
    orig_boards = dict(shared_state.board_data)
    try:
        shared_state.board_data["b"] = {"lockdown": False}
        shared_state.board_data["po"] = {"lockdown": False}
        cb = MagicMock()
        cb.from_user = MagicMock(id=1)
        cb.data = "admin_menu:lockdown"
        cb.answer = AsyncMock()
        with patch.object(admin_manager, "is_admin", return_value=True), \
             patch.object(admin_manager, "board_data", shared_state.board_data), \
             patch("common.database.set_system_setting", AsyncMock()):
            await admin_manager.process_admin_menu(cb, board_id="b")
        assert shared_state.board_data["b"]["lockdown"] is True
        assert shared_state.board_data["po"]["lockdown"] is True
    finally:
        shared_state.board_data.clear()
        shared_state.board_data.update(orig_boards)

    # /archive and admin_archive: registered ONLY on archive_admin_router, not duplicated on router
    arch_cmds = [h.callback.__name__ for h in admin_manager.archive_admin_router.message.handlers]
    router_cmds = [h.callback.__name__ for h in admin_manager.router.message.handlers]
    assert "cmd_archive_manage" in arch_cmds
    assert "cmd_archive_manage" not in router_cmds

    arch_cbs = [h.callback.__name__ for h in admin_manager.archive_admin_router.callback_query.handlers]
    router_cbs = [h.callback.__name__ for h in admin_manager.router.callback_query.handlers]
    assert "on_admin_archive_callback" in arch_cbs
    assert "on_admin_archive_callback" not in router_cbs


# ---------------------------------------------------------------------------
# 7. ai_manager.py
# ---------------------------------------------------------------------------

def test_ai_manager_extract_music_metadata_duration_ascii_decimal():
    def _make_msg(dur):
        m = MagicMock()
        m.audio = MagicMock(
            file_id="f1",
            performer="Artist",
            title="Track",
            file_name="Artist - Track.mp3",
            duration=dur,
            file_size=1024,
            mime_type="audio/mpeg",
        )
        m.document = None
        return m

    assert ai_manager.extract_music_metadata(_make_msg("125"))["duration"] == 125
    assert ai_manager.extract_music_metadata(_make_msg("²"))["duration"] == 0
    assert ai_manager.extract_music_metadata(_make_msg("٣٠"))["duration"] == 0
