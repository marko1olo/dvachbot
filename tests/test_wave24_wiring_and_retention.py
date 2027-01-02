# -*- coding: utf-8 -*-
"""Wave 24 tests: shadow_audit_router mount ordering and CollageCopies retention."""

from __future__ import annotations

import sqlite3
import time
from unittest.mock import AsyncMock, patch

import pytest

import common.database as cdb
import main
import shadow_audit


def test_shadow_audit_router_mounted_before_fallback_and_message_router():
    sub_routers = list(main.dp.sub_routers)
    assert shadow_audit.shadow_audit_router in sub_routers
    idx_shadow = sub_routers.index(shadow_audit.shadow_audit_router)
    idx_fallback = sub_routers.index(main._fallback_router)
    idx_msg = sub_routers.index(main.message_router)
    assert idx_shadow < idx_fallback < idx_msg


@pytest.mark.asyncio
async def test_clean_old_postcopies_daily_cleans_aged_collage_copies(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    old_ts = now - 10 * 86400
    fresh_ts = now - 3600

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', 1, ?, '{}')",
        (100, old_ts),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', 1, ?, '{}')",
        (200, fresh_ts),
    )
    await db.execute("INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (100, 10, 1001)")
    await db.execute("INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (200, 10, 2001)")
    await db.execute("INSERT INTO CollageCopies (parent_post_num, recipient_id, message_id) VALUES (100, 10, 1002)")
    await db.execute("INSERT INTO CollageCopies (parent_post_num, recipient_id, message_id) VALUES (200, 10, 2002)")
    await db.commit()

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch.object(cdb, "_passive_wal_checkpoint", AsyncMock()):
        deleted = await cdb.clean_old_postcopies_daily(retention_days=3, batch_size=100)

    assert deleted == 2
    async with db.execute("SELECT post_num FROM PostCopies ORDER BY post_num") as cur:
        assert [r[0] for r in await cur.fetchall()] == [200]
    async with db.execute("SELECT parent_post_num FROM CollageCopies ORDER BY parent_post_num") as cur:
        assert [r[0] for r in await cur.fetchall()] == [200]


def test_sync_cleanup_telegram_copies_cleans_aged_collage_copies():
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE Posts (post_num INTEGER PRIMARY KEY, timestamp REAL)")
        con.execute("CREATE TABLE PostCopies (post_num INTEGER, recipient_id INTEGER, message_id INTEGER)")
        con.execute("CREATE TABLE CollageCopies (parent_post_num INTEGER, recipient_id INTEGER, message_id INTEGER)")
        con.execute("CREATE TABLE ChannelCopies (post_num INTEGER, channel_id INTEGER, message_id INTEGER)")
        now = time.time()
        con.executemany(
            "INSERT INTO Posts (post_num, timestamp) VALUES (?, ?)",
            [(1, now - 10 * 86400), (2, now - 100), (3, now - 50)],
        )
        con.executemany(
            "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (?, 1, ?)",
            [(1, 10), (2, 20), (3, 30)],
        )
        con.executemany(
            "INSERT INTO CollageCopies (parent_post_num, recipient_id, message_id) VALUES (?, 1, ?)",
            [(1, 11), (2, 21), (3, 31)],
        )
        con.commit()

        cdb._cleanup_telegram_copies(con, retention_seconds=3 * 86400, retention_limit=1)

        assert [r[0] for r in con.execute("SELECT post_num FROM PostCopies ORDER BY post_num").fetchall()] == [2, 3]
        assert [r[0] for r in con.execute("SELECT parent_post_num FROM CollageCopies ORDER BY parent_post_num").fetchall()] == [2, 3]
    finally:
        con.close()
