# -*- coding: utf-8 -*-
"""Regression tests for /wordcloud Pillow fallback (when optional wordcloud pkg is missing)."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import user_manager


def test_render_wordcloud_pillow_generates_valid_png_with_cyrillic():
    words = ["база", "база", "база", "тред", "тред", "анон", "пикча", "шекели", "board", "ёжик"] * 3
    buf = user_manager._render_wordcloud_pillow(words, width=800, height=480, max_words=50)
    raw = buf.read()
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(raw) > 2000


@pytest.mark.asyncio
async def test_cmd_wordcloud_works_without_wordcloud_package(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    sample_posts = [
        {"type": "text", "text": "База треда <b>анон</b> ёжик https://example.com"},
        {"type": "media_group", "caption": "Классный альбом пикча база база"},
        {"type": "photo", "caption": "Шекели и рынок на борде"},
    ]
    for obj in sample_posts:
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', 101, ?, ?, 0)",
            (json.dumps(obj, ensure_ascii=False), now_ts - 60),
        )
    # Shadowed post must be excluded
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', 102, ?, ?, 1)",
        (json.dumps({"type": "text", "text": "скрытыйспам"}), now_ts - 30),
    )
    await db.commit()

    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()

    msg = MagicMock()
    msg.answer = AsyncMock(return_value=status_msg)
    msg.answer_photo = AsyncMock()

    with patch.object(user_manager, "HAS_WORDCLOUD", False), \
         patch.object(user_manager, "WordCloud", None), \
         patch.object(user_manager, "get_pool", AsyncMock(return_value=db)), \
         patch.object(user_manager, "spawn_task", side_effect=lambda c: c.close()):
        await user_manager.cmd_wordcloud(msg, board_id="b", stream="ru")

    msg.answer_photo.assert_awaited_once()
    sent_photo = msg.answer_photo.call_args.kwargs["photo"]
    assert sent_photo.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert "/b/" in msg.answer_photo.call_args.kwargs["caption"]
    assert status_msg.delete.called


@pytest.mark.asyncio
async def test_main_cmd_wordcloud_delegates_without_wordcloud_package(isolated_test_db):
    import main

    db = isolated_test_db
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', 101, ?, ?, 0)",
        (json.dumps({"type": "text", "text": "проверка делегации облака слов база база"}, ensure_ascii=False), time.time() - 30),
    )
    await db.commit()

    status_msg = MagicMock()
    status_msg.edit_text = AsyncMock()
    status_msg.delete = AsyncMock()

    msg = MagicMock()
    msg.answer = AsyncMock(return_value=status_msg)
    msg.answer_photo = AsyncMock()

    with patch.object(user_manager, "HAS_WORDCLOUD", False), \
         patch.object(user_manager, "WordCloud", None), \
         patch.object(user_manager, "get_pool", AsyncMock(return_value=db)), \
         patch.object(user_manager, "spawn_task", side_effect=lambda c: c.close()):
        await main.cmd_wordcloud(msg, board_id="b", stream="ru")

    msg.answer_photo.assert_awaited_once()
    sent_photo = msg.answer_photo.call_args.kwargs["photo"]
    assert sent_photo.data.startswith(b"\x89PNG\r\n\x1a\n")
    status_msg.delete.assert_awaited_once()
