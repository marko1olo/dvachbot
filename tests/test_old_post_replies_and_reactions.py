# -*- coding: utf-8 -*-
"""Regression tests for replies and reactions on old posts evicted from RAM (cold DB PostCopies lookup)."""

from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMediaGroup, SendMessage

import broadcaster
import common.database as database
import common.db_pool as db_pool
import shared_state
from common.spam_filter import check_link_or_ad_spam


@pytest_asyncio.fixture
async def cold_ram_and_isolated_db(isolated_test_db):
    """Initialize schema in isolated_test_db and clear RAM post/copy maps before and after each test."""
    await database.initialize_database()
    async with shared_state.storage_lock:
        shared_state.messages_storage.clear()
        shared_state.post_to_messages.clear()
        shared_state.message_to_post.clear()
    orig_board_data = dict(shared_state.board_data)
    shared_state.board_data["b"] = {
        "users": {"active": {101, 202, 303}, "banned": set()},
        "user_settings": {
            101: {"hide": set()},  # intentionally omits 'nsfw' to test KeyError guard
            202: {"nsfw": True, "hide": set()},
            303: {"nsfw": False, "hide": set()},
        },
        "threads_data": {},
        "shadow_mutes": {},
        "reaction_banned_users": set(),
    }
    yield isolated_test_db
    async with shared_state.storage_lock:
        shared_state.messages_storage.clear()
        shared_state.post_to_messages.clear()
        shared_state.message_to_post.clear()
    shared_state.board_data.clear()
    shared_state.board_data.update(orig_board_data)


async def _seed_old_post(
    post_num: int,
    author_id: int,
    copies: list[tuple[int, int]],
    *,
    board_id: str = "b",
    content: dict | None = None,
    timestamp: float = 1798000000.0,
) -> None:
    db = await db_pool.get_pool()
    payload = content or {
        "type": "text",
        "text": f"Старый пост #{post_num}",
        "post_num": post_num,
        "header": f"Пост №{post_num}",
        "reactions": {"users": {999: ["👍"]}},
    }
    import json
    async with db_pool.db_transaction(db):
        await db.execute(
            "INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
            (post_num, board_id, author_id, json.dumps(payload, ensure_ascii=False), timestamp),
        )
    await database.add_post_copies(post_num, copies)


def _make_fake_bot(sent_log: list[tuple[str, dict]]):
    bot = MagicMock()
    bot.token = "test_token"
    msg_counter = {"n": 9000}

    async def _send_message(**kwargs):
        msg_counter["n"] += 1
        sent_log.append(("send_message", kwargs))
        return SimpleNamespace(message_id=msg_counter["n"])

    async def _send_photo(**kwargs):
        msg_counter["n"] += 1
        sent_log.append(("send_photo", kwargs))
        return SimpleNamespace(message_id=msg_counter["n"], photo=[SimpleNamespace(file_id="fid_photo_ok")])

    async def _send_media_group(**kwargs):
        msg_counter["n"] += 1
        sent_log.append(("send_media_group", kwargs))
        return [
            SimpleNamespace(message_id=msg_counter["n"], photo=[SimpleNamespace(file_id="fid_mg_1")]),
            SimpleNamespace(message_id=msg_counter["n"] + 1, photo=[SimpleNamespace(file_id="fid_mg_2")]),
        ]

    bot.send_message = AsyncMock(side_effect=_send_message)
    bot.send_photo = AsyncMock(side_effect=_send_photo)
    bot.send_media_group = AsyncMock(side_effect=_send_media_group)
    return bot


@pytest.mark.asyncio
async def test_reply_to_old_evicted_post_uses_cold_db_and_lowest_anchor_mid(cold_ram_and_isolated_db):
    """When RAM maps are completely empty, broadcaster resolves author/copies from SQLite and picks min(msg_id)."""
    old_pnum = 638000
    # Insert out-of-order copies for recipient 202 (album/split-caption post) and single copy for 101
    await _seed_old_post(
        old_pnum,
        author_id=101,
        copies=[(101, 5001), (202, 5099), (202, 5010), (202, 5050), (303, 5020)],
    )
    # Confirm cold RAM state
    assert old_pnum not in shared_state.messages_storage
    assert old_pnum not in shared_state.post_to_messages
    assert len(shared_state.message_to_post) == 0

    sent_log: list[tuple[str, dict]] = []
    bot = _make_fake_bot(sent_log)
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={101, 202, 303},
        content={
            "type": "text",
            "text": "Ответ на очень старый пост",
            "header": "Пост №640000",
            "post_num": 640000,
            "reply_to_post": str(old_pnum),  # string form from JSON must still resolve int keys
        },
        reply_info={},
    )
    with patch.object(broadcaster.main, "board_data", shared_state.board_data, create=True), \
         patch.object(broadcaster, "get_post_copies", wraps=database.get_post_copies) as spy_copies, \
         patch("common.board_config.BOARD_CONFIG", {"b": {"token": "test_token"}}):
        # Return copies in reverse order to prove anchor selection does not depend on SQLite row order
        async def _unordered_copies(pnum):
            rows = await database.get_post_copies(pnum)
            return sorted(rows, key=lambda pair: -pair[1])
        spy_copies.side_effect = _unordered_copies

        res = await broadcaster.send_message_to_users(cfg)

    assert len(res) == 3
    by_uid = {kw["chat_id"]: kw for _, kw in sent_log}
    assert by_uid[101]["reply_to_message_id"] == 5001
    assert "🔴 Пост" in by_uid[101]["text"]  # direct reply author highlight preserved from cold DB
    assert by_uid[202]["reply_to_message_id"] == 5010  # lowest anchor msg_id, NOT 5099
    assert by_uid[303]["reply_to_message_id"] == 5020

    # Cold DB hydration populated messages_storage with datetime timestamp & reactions, and all album copies in message_to_post
    hydrated = shared_state.messages_storage[old_pnum]
    assert isinstance(hydrated["timestamp"], datetime)
    assert hydrated["timestamp"].tzinfo == UTC
    assert hydrated["reactions"] == {"users": {"999": ["👍"]}}
    assert shared_state.message_to_post[(202, 5099)] == old_pnum
    assert shared_state.message_to_post[(202, 5050)] == old_pnum
    assert shared_state.message_to_post[(202, 5010)] == old_pnum


@pytest.mark.asyncio
async def test_broadcast_missing_nsfw_key_in_user_settings_does_not_raise_keyerror(cold_ram_and_isolated_db):
    """Partial user_settings dict lacking 'nsfw' (e.g. {'hide': set()}) must not crash broadcaster._send_one."""
    sent_log: list[tuple[str, dict]] = []
    bot = _make_fake_bot(sent_log)
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={101, 202},
        content={
            "type": "photo",
            "file_id": "AgACAgIAAxkTestFid",
            "caption": "Фото для проверки nsfw KeyError",
            "header": "Пост №640001",
            "post_num": 640001,
        },
        reply_info={},
    )
    with patch.object(broadcaster.main, "board_data", shared_state.board_data, create=True), \
         patch("common.board_config.BOARD_CONFIG", {"b": {"token": "test_token"}}):
        res = await broadcaster.send_message_to_users(cfg)

    assert len(res) == 2
    by_uid = {kw["chat_id"]: kw for _, kw in sent_log}
    assert by_uid[101].get("has_spoiler") is not True
    assert by_uid[202].get("has_spoiler") is True


@pytest.mark.asyncio
async def test_media_group_reply_to_deleted_old_post_retries_without_reply_instead_of_dropping_album(cold_ram_and_isolated_db):
    """If Telegram returns 'message to be replied not found' for send_media_group, retry with reply_to_message_id=None."""
    old_pnum = 637500
    await _seed_old_post(old_pnum, author_id=101, copies=[(303, 7777)])

    calls: list[int | None] = []

    async def _mg_side_effect(**kwargs):
        calls.append(kwargs.get("reply_to_message_id"))
        if kwargs.get("reply_to_message_id") is not None:
            raise TelegramBadRequest(
                method=SendMediaGroup(chat_id=kwargs["chat_id"], media=[]),
                message="Bad Request: message to be replied not found",
            )
        return [
            SimpleNamespace(message_id=8881, photo=[SimpleNamespace(file_id="fid_1")]),
            SimpleNamespace(message_id=8882, photo=[SimpleNamespace(file_id="fid_2")]),
        ]

    bot = _make_fake_bot([])
    bot.send_media_group = AsyncMock(side_effect=_mg_side_effect)
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={303},
        content={
            "type": "media_group",
            "media": [
                {"type": "photo", "media": "fid_a", "file_id": "fid_a"},
                {"type": "photo", "media": "fid_b", "file_id": "fid_b"},
            ],
            "caption": "Альбом ответом на удалённый старый пост",
            "header": "Пост №640002",
            "post_num": 640002,
            "reply_to_post": old_pnum,
        },
        reply_info={},
    )
    with patch.object(broadcaster.main, "board_data", shared_state.board_data, create=True), \
         patch("common.board_config.BOARD_CONFIG", {"b": {"token": "test_token"}}):
        res = await broadcaster.send_message_to_users(cfg)

    assert len(res) == 1
    assert calls == [7777, None]
    bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_cold_db_reaction_lookup_and_reply_resolution(cold_ram_and_isolated_db):
    """Cold DB PostCopies lookup resolves both old-post reaction target and reply_to_post when RAM is empty."""
    old_pnum = 637000
    await _seed_old_post(old_pnum, author_id=101, copies=[(101, 4401), (202, 4402)])

    # Exact lookup used by message_router.resolve_reply_from_message & handle_message_reaction
    info = await database.get_post_info_by_copy(202, 4402)
    assert info == (old_pnum, 101)

    copies = await database.get_post_copies(old_pnum)
    assert sorted(copies) == [(101, 4401), (202, 4402)]

    # Verify post_data content/reactions are intact from cold SQLite read
    db_post = await database.get_post_by_num(old_pnum)
    assert db_post is not None
    assert db_post["author_id"] == 101
    assert db_post["content"]["reactions"]["users"] == {"999": ["👍"]}

    # Also confirm plain text reply_to_message_id retry path works cleanly
    calls: list[int | None] = []

    async def _txt_side_effect(**kwargs):
        calls.append(kwargs.get("reply_to_message_id"))
        if kwargs.get("reply_to_message_id") is not None:
            raise TelegramBadRequest(
                method=SendMessage(chat_id=kwargs["chat_id"], text=kwargs["text"]),
                message="Bad Request: message to be replied not found",
            )
        return SimpleNamespace(message_id=9100)

    bot = _make_fake_bot([])
    bot.send_message = AsyncMock(side_effect=_txt_side_effect)
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={202},
        content={
            "type": "text",
            "text": "Текстовый ответ на удалённую копию",
            "header": "Пост №640003",
            "post_num": 640003,
            "reply_to_post": old_pnum,
        },
        reply_info={},
    )
    with patch.object(broadcaster.main, "board_data", shared_state.board_data, create=True), \
         patch("common.board_config.BOARD_CONFIG", {"b": {"token": "test_token"}}):
        res = await broadcaster.send_message_to_users(cfg)

    assert len(res) == 1
    assert calls == [4402, None]


def test_spam_filter_catches_real_scam_samples_without_false_positives():
    """Exact decoded DB scam posts (#638998, #639022, #639302) are blocked; normal messages stay clean."""
    scam_samples = [
        (8019871856, "b", "@sodfhuisdhbot", 4),
        (8019871856, "b", "@sodfhuisdhbot", 100),  # random handle blocked even for high post count
        (8019871856, "b", "бесплатный шерлок\n@tensor9437g1d_bot", 4),
        (8019871856, "b", "бесплатный шерлок\n@tensor9437g1d_bot", 100),
        (142688871, "sex", "🎁 Я только что выбил Astral Shard за 350$ в Mell Gifts — попробуй и ты! Там есть бесплатный прокрут.", 2),
        (142688871, "sex", "🎁 Я только что выбил Astral Shard за 350$ в Mell Gifts — попробуй и ты! Там есть бесплатный прокрут.", 100),
        (999999, "b", "Бесплатный пробив по номеру t.me/find9912x_bot", 50),
    ]
    for uid, bid, text, pcount in scam_samples:
        flagged, reason = check_link_or_ad_spam(uid, bid, text, posts_count=pcount, account_age_days=0.0)
        assert flagged is True, f"Missed scam sample: {text!r} (pcount={pcount})"
        assert reason

    clean_samples = [
        (12345, "b", "@dvach_chatbot", 1),
        (12345, "b", "Попробуй официального @tgach_archive для старых тредов", 10),
        (12345, "b", "Я недавно пересматривал сериал Шерлок, концовка так себе", 10),
        (12345, "b", "Хороший бот @musicbot, удобно искать треки в группе", 10),
        (12345, "b", "Я выбил редкий нож в кс за 350$, продал на маркете", 10),
        (12345, "b", "https://t.me/tgchan_archive", 1),
        (12345, "b", "https://t.me/normalchannelnews", 80),
        (12345, "b", "@helperbot", 80),
    ]
    for uid, bid, text, pcount in clean_samples:
        flagged, reason = check_link_or_ad_spam(uid, bid, text, posts_count=pcount, account_age_days=60.0)
        assert flagged is False, f"False positive on {text!r}: {reason}"
