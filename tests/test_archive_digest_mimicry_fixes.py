# -*- coding: utf-8 -*-
"""
Behavioral regression tests for:
1. Dead archive channel (-1002940230858) suppression and GET fallback to BEST_CHANNEL_ID.
2. Daily digest banned-channel skip, candidate priority, vote deduplication,
   unique-reactor tie-breaking, non-binary buckets, and tightened copy.
3. Reaction mimicry strict emoji allowlist, 1-emoji-per-virtual-user cap,
   forwarded/digest exclusion, and self-harm/suicide-bait exclusion.
"""

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

import archive_manager
import daily_digest
import reaction_mimicry_engine
import reaction_mimicry_worker
import shared_state
from common.config import DEAD_ARCHIVE_CHANNEL_IDS


# ---------------------------------------------------------------------------
# 1. Dead channel -1002940230858 & archive GET fallback to BEST_CHANNEL_ID
# ---------------------------------------------------------------------------


def test_dead_archive_channel_contains_2940230858():
    assert -1002940230858 in DEAD_ARCHIVE_CHANNEL_IDS


def test_resolve_fallback_news_channel_id_falls_back_to_best_channel(monkeypatch):
    archive_manager._INACCESSIBLE_CHANNELS.clear()
    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    with patch.object(shared_state, "NEWS_CHANNEL_ID", 0, create=True), \
         patch.object(shared_state, "BEST_CHANNEL_ID", -1002827087363):
        assert archive_manager._resolve_fallback_news_channel_id() == -1002827087363


def test_resolve_fallback_news_channel_id_skips_dead_and_banned(monkeypatch):
    archive_manager._INACCESSIBLE_CHANNELS.clear()
    monkeypatch.setenv("NEWS_CHANNEL_ID", "-1002940230858")
    monkeypatch.setenv("BEST_CHANNEL_ID", "-1002827087363")
    with patch.object(shared_state, "NEWS_CHANNEL_ID", -1002940230858, create=True), \
         patch.object(shared_state, "BEST_CHANNEL_ID", -1002827087363):
        assert archive_manager._resolve_fallback_news_channel_id() == -1002827087363
        # When BEST_CHANNEL_ID is also in banned_ids, return 0
        assert archive_manager._resolve_fallback_news_channel_id({-1002827087363}) == 0


@pytest.mark.asyncio
async def test_post_special_num_delivers_get_to_best_channel_when_archive_dead(
    isolated_test_db, monkeypatch
):
    db = isolated_test_db
    archive_manager._INACCESSIBLE_CHANNELS.clear()
    archive_manager._BOT_INACCESSIBLE_CHANNELS.clear()
    archive_manager._LAST_MISSING_ARCHIVE_WARN_TS = 0.0

    now = time.time()
    await db.execute(
        "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, created_at, updated_at) "
        "VALUES (?, 'public_open', 'banned', ?, ?)",
        (-1002940230858, now, now),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) "
        "VALUES (640000, 'b', 42, '{}', ?)",
        (now,),
    )

    bot = AsyncMock()
    bot.id = 77
    bot.token = "tok_test"
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=9001))

    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    with patch.object(archive_manager, "ARCHIVE_CHANNEL_ID", -1002940230858), \
         patch.object(archive_manager, "_LAST_SYNCED_ARCHIVE_CHANNEL_ID", -1002940230858), \
         patch.object(shared_state, "NEWS_CHANNEL_ID", 0, create=True), \
         patch.object(shared_state, "BEST_CHANNEL_ID", -1002827087363):
        await archive_manager.post_special_num_to_channel(
            {"b": bot}, "b", 640000, 6, {"type": "text", "text": "GET 640000"}, 42
        )

    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.args[0] == -1002827087363


# ---------------------------------------------------------------------------
# 2. Daily digest: banned channel skip, priority, dedupe, non-binary buckets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_daily_digest_skips_banned_and_prefers_best_channel(
    isolated_test_db, monkeypatch
):
    db = isolated_test_db
    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    monkeypatch.delenv("NEWS_CHANNEL", raising=False)
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    banned_storage = -100555000999
    live_best = -1002827087363
    now = time.time()
    await db.execute(
        "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, title, priority, created_at, updated_at) "
        "VALUES (?, 'private_storage', 'banned', 'BannedStorage', 1, ?, ?)",
        (banned_storage, now, now),
    )

    attempted = []

    async def _send(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        if chat_id in (banned_storage, -1002940230858):
            raise TelegramBadRequest(
                method=SendMessage(chat_id=chat_id, text=text),
                message="Bad Request: chat not found",
            )
        return MagicMock(message_id=55)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=_send)
    stats = daily_digest.DailyReactionStats(
        digest_date="2026-12-30",
        start_ts=now - 86400,
        end_ts=now,
        total_posts=10,
        total_reactions=20,
    )

    with patch("common.config.STORAGE_CHANNELS", {"ru": banned_storage, "b": -1002940230858}), \
         patch.object(shared_state, "BEST_CHANNEL_ID", live_best), \
         patch.object(shared_state, "NEWS_CHANNEL_ID", 0, create=True):
        ok = await daily_digest.publish_daily_digest(bot, stats, db=db)

    assert ok is True
    assert banned_storage not in attempted
    assert -1002940230858 not in attempted
    assert attempted == [live_best]


@pytest.mark.asyncio
async def test_publish_daily_digest_skips_banned_storage_even_without_best(
    isolated_test_db, monkeypatch
):
    db = isolated_test_db
    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    monkeypatch.delenv("NEWS_CHANNEL", raising=False)
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    banned_storage = -100555000888
    live_archive = -100555000777
    now = time.time()
    await db.execute(
        "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, title, priority, created_at, updated_at) "
        "VALUES (?, 'private_storage', 'banned', 'BannedRu', 1, ?, ?)",
        (banned_storage, now, now),
    )
    await db.execute(
        "INSERT OR REPLACE INTO ArchiveChannels (channel_id, role, status, title, priority, created_at, updated_at) "
        "VALUES (?, 'public_open', 'active', 'LiveArch', 2, ?, ?)",
        (live_archive, now, now),
    )

    attempted = []

    async def _send(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        return MagicMock(message_id=77)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=_send)
    stats = daily_digest.DailyReactionStats(
        digest_date="2026-12-29",
        start_ts=now - 86400,
        end_ts=now,
    )

    with patch("common.config.STORAGE_CHANNELS", {"ru": banned_storage}), \
         patch.object(shared_state, "BEST_CHANNEL_ID", 0), \
         patch.object(shared_state, "NEWS_CHANNEL_ID", 0, create=True):
        ok = await daily_digest.publish_daily_digest(bot, stats, db=db)

    assert ok is True
    assert banned_storage not in attempted
    assert attempted == [live_archive]


@pytest.mark.asyncio
async def test_collect_daily_digest_dedupes_premium_multi_emoji_and_tiebreaks_unique_reactors(
    isolated_test_db
):
    db = isolated_test_db
    start_ts = 1764200000.0
    end_ts = start_ts + 86400

    # Author 101: earlier post, 2 positive votes from the SAME reactor (201) across 2 posts
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
        "VALUES (1001, 'b', 101, ?, 'Earlier post 1', ?)",
        (json.dumps({"text": "Earlier post 1", "reactions": {"users": {"201": ["👍", "🔥", "❤️", "😂"]}}}), start_ts + 10),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
        "VALUES (1002, 'b', 101, ?, 'Earlier post 2', ?)",
        (json.dumps({"text": "Earlier post 2", "reactions": {"users": {"201": ["💯", "👌"]}}}), start_ts + 20),
    )
    # Author 102: later post, 2 positive votes from 2 DISTINCT reactors (301, 302) -> wins tie-break!
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
        "VALUES (1003, 'b', 102, ?, 'Later post', ?)",
        (json.dumps({"text": "Later post", "reactions": {"users": {"301": ["👍", "🔥"], "302": ["❤️"]}}}), start_ts + 100),
    )
    # Author 103: negative reactions from 1 user stacking 💩 + 🤡 + 🤮 -> counts as 1
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
        "VALUES (1004, 'b', 103, ?, 'Bad take', ?)",
        (json.dumps({"text": "Bad take", "reactions": {"users": {"401": ["💩", "🤡", "🤮"]}}}), start_ts + 200),
    )

    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2026-12-30")

    assert stats.based_op_id == 102
    assert stats.based_op_reactions == 2
    assert stats.clown_id == 103
    assert stats.clown_reactions == 1
    # 1001: pos=1 + laugh=1; 1002: pos=1; 1003: pos=2; 1004: neg=1 -> total=6
    assert stats.positive_reactions_total == 4
    assert stats.laugh_reactions_total == 1
    assert stats.negative_reactions_total == 1
    assert stats.total_reactions == 6


@pytest.mark.asyncio
async def test_collect_and_format_non_binary_buckets_and_tightened_copy(isolated_test_db):
    db = isolated_test_db
    start_ts = 1764200000.0
    end_ts = start_ts + 86400

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, text_content, timestamp) "
        "VALUES (2001, 'b', 501, ?, 'Deep night pasta', ?)",
        (
            json.dumps({
                "text": "Deep night pasta",
                "reactions": {
                    "users": {
                        "601": ["🤣"],
                        "602": ["😢"],
                        "603": ["🙏"],
                        "604": ["🤔"],
                    }
                },
            }),
            start_ts + 50,
        ),
    )

    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, "2026-12-31")

    assert stats.laugh_reactions_total == 1
    assert stats.drama_reactions_total == 2  # 😢 + 🙏
    assert stats.thinking_reactions_total == 1  # 🤔
    assert stats.sacred_pasta_post_num == 2001
    assert stats.sacred_pasta_reactions == 3  # 😢, 🙏, 🤔 from 3 distinct users
    assert stats.total_reactions == 4

    # Give clown a count so clown block is rendered too
    stats.clown_id = 999
    stats.clown_reactions = 3
    card = daily_digest.format_daily_digest_card(stats, stream="ru")

    assert "Угар/Ор" in card
    assert "Мысли/Шок" in card
    assert "Драма" in card
    assert "Сорт говна суток (Главный Опущенный)" not in card
    assert "смыт в унитаз" not in card
    assert "кусков говна, сажи и блевоты" not in card


# ---------------------------------------------------------------------------
# 3. Mimicry: strict emoji allowlist, 1-emoji cap, forward/digest & self-harm skip
# ---------------------------------------------------------------------------


def test_mimicry_personas_use_single_allowlisted_emoji():
    for p_name, conf in reaction_mimicry_engine.PERSONAS.items():
        for opt in conf["reaction_options"]:
            assert len(opt) == 1, f"{p_name} option {opt} must have 1 emoji"
            assert opt[0] in reaction_mimicry_engine.ALLOWED_MIMICRY_EMOJIS


def test_parse_collective_anon_rejects_words_and_off_palette_and_caps_one():
    raw = json.dumps({
        "101": ["база", "ator", "👍", "🔥"],
        "102": ["🧠", "🗿", "✨", "💖", "🤔", "🧐", "🤯"],
        "103": ["❤️", "😂"],
        "104": ["база"],
        "105": ["🤡", "🤣"],
    }, ensure_ascii=False)

    parsed = reaction_mimicry_engine.parse_collective_anon_batch_response(raw)

    assert parsed == {
        101: ["👍"],
        103: ["❤"],
        105: ["🤡"],
    }
    assert 102 not in parsed
    assert 104 not in parsed


@pytest.mark.asyncio
async def test_local_apply_mimicry_caps_one_emoji_and_rejects_invalid():
    post_num = 991234
    post_data = {
        "author_id": 12345,
        "board_id": "b",
        "timestamp": time.time() - 100,
        "content": {"text": "Обычный пост", "type": "text"},
        "reactions": {"users": {}},
    }
    async with reaction_mimicry_worker.storage_lock:
        reaction_mimicry_worker.messages_storage[post_num] = post_data

    try:
        with patch("reaction_mimicry_worker.update_post_content", new_callable=AsyncMock) as mock_upd, \
             patch("reaction_mimicry_worker.spawn_task", side_effect=lambda coro: coro.close()):
            bad = await reaction_mimicry_worker._local_apply_mimic_reaction_to_post(
                post_num=post_num,
                virtual_user_id=770100010,
                emojis=["база", "🧠"],
                bot_instance=None,
                board_id="b",
            )
            assert bad is False
            mock_upd.assert_not_awaited()

            ok = await reaction_mimicry_worker._local_apply_mimic_reaction_to_post(
                post_num=post_num,
                virtual_user_id=770100010,
                emojis=["❤️", "🔥"],
                bot_instance=None,
                board_id="b",
            )
            assert ok is True
            assert post_data["reactions"]["users"][770100010] == ["❤"]
            mock_upd.assert_awaited_once()
    finally:
        async with reaction_mimicry_worker.storage_lock:
            reaction_mimicry_worker.messages_storage.pop(post_num, None)


def test_mimicry_excludes_forwards_digests_and_self_harm_bait():
    # Forwarded post (#639628)
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "is_forward": True,
        "content": {"text": "Пересланный пост"},
    }) is True
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "content": {"text": "Пересланный из канала", "forward_from_chat": {"id": -1001}},
    }) is True

    # System digest post (#639628)
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "content": {"text": "📰 <b>СУТОЧНЫЙ ДАЙДЖЕСТ РЕАКЦИЙ ТГАЧ | 2026-12-30</b>"},
    }) is True
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "is_digest": True,
        "content": {"text": "Дайджест"},
    }) is True
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "content": {"type": "digest", "text": "Итоги дня"},
    }) is True

    # Self-harm / suicide-bait posts (#639859)
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "content": {"text": "Честно говоря, советую закончить жизнь прямо сейчас"},
    }) is True
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "text": "покончи с собой",
    }) is True
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "content": {"text": "Вскройся и не пиши сюда"},
    }) is True

    # Ordinary /b/ posts remain eligible
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "content": {"text": "Когда сегодня выйдет дайджест? Жду итоги"},
    }) is False
    assert reaction_mimicry_worker._is_excluded_ai_or_system_post({
        "author_id": 123,
        "content": {"text": "Убейся об стену со своим говнокодом, лол"},
    }) is False
