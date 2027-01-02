# -*- coding: utf-8 -*-
"""Regression tests preventing re-broadcast of already-delivered posts via BroadcastQueue."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, patch

import pytest

import common.database as cdb


@pytest.mark.asyncio
async def test_get_and_clear_broadcast_queue_skips_posts_with_existing_post_copies(isolated_test_db):
    db = isolated_test_db
    now = time.time()

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (71001, 'b', 111, ?, ?)",
        (json.dumps({"type": "text", "text": "old delivered"}), now - 86400 * 20),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (71002, 'b', 222, ?, ?)",
        (json.dumps({"type": "text", "text": "brand new site post"}), now),
    )
    await db.execute(
        "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (71001, 999, 55501)"
    )
    await db.execute(
        "INSERT INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (71001, ?, 0)",
        (now,),
    )
    await db.execute(
        "INSERT INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (71002, ?, 0)",
        (now,),
    )
    await db.commit()

    batch = await cdb.get_and_clear_broadcast_queue()
    assert [p["post_num"] for p in batch] == [71002]

    async with db.execute(
        "SELECT post_num, is_sent_to_tg FROM BroadcastQueue ORDER BY post_num"
    ) as cur:
        rows = await cur.fetchall()
    assert rows == [(71001, 1), (71002, 0)]


@pytest.mark.asyncio
async def test_api_mod_decision_ignore_sets_is_sent_to_tg_one(isolated_test_db):
    from site_tgach import main as site_main

    db = isolated_test_db
    now = time.time()
    post_num = 71003
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (?, 'b', 333, ?, ?, 1)",
        (post_num, json.dumps({"type": "photo", "is_censored": True, "deepcheck_temp_shadow": True}), now - 3600),
    )
    await db.execute(
        "INSERT INTO ModQueue (id, post_num, file_id, reason, score, status, created_at) VALUES (501, ?, 'fid_501', 'AI Check Failure', 0.7, 'pending', ?)",
        (post_num, now - 3000),
    )
    await db.commit()

    decision = site_main.ModDecision(queue_id=501, post_num=post_num, action="ignore")
    with patch.object(site_main, "get_pool", AsyncMock(return_value=db)), \
         patch.object(site_main, "resolve_mod_queue", AsyncMock()), \
         patch.object(site_main, "log_system_event"):
        res = await site_main.api_mod_decision(decision, user={"is_admin": True})

    assert res == {"status": "ok"}
    async with db.execute("SELECT is_shadow, content FROM Posts WHERE post_num = ?", (post_num,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    assert row[0] == 0
    content = json.loads(row[1])
    assert "is_censored" not in content
    assert "deepcheck_temp_shadow" not in content

    async with db.execute("SELECT is_sent_to_tg FROM BroadcastQueue WHERE post_num = ?", (post_num,)) as cur:
        bq_row = await cur.fetchone()
    assert bq_row == (1,)
