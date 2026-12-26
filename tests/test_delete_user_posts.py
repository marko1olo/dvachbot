import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
_scripts_dir = str(Path(__file__).resolve().parents[1] / 'scripts')
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)

from delete_user_posts import delete_user_posts  # noqa: E402
import post_helpers  # noqa: E402
import archive_manager  # noqa: E402


@pytest.mark.asyncio
async def test_delete_user_posts_basic(isolated_test_db):
    """Real SQLite test: delete_user_posts removes posts, threads, PM copies, and all ChannelCopies."""
    db = isolated_test_db
    bot = AsyncMock()
    bot.id = 101
    bot.delete_message = AsyncMock(return_value=True)

    now = time.time()
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, thread_id) "
        "VALUES (1, 'b', 123, ?, ?, '1')",
        (json.dumps({"type": "text", "text": "op"}), now),
    )
    await db.execute(
        "INSERT INTO Threads (thread_id, board_id, thread_num, op_id, title, created_at, last_updated_at) "
        "VALUES ('1', 'b', 1, 123, 't1', ?, ?)",
        (now, now),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, thread_id) "
        "VALUES (2, 'b', 999, ?, ?, '1')",
        (json.dumps({"type": "text", "text": "reply"}), now),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (3, 'b', 123, ?, ?)",
        (json.dumps({"type": "text", "text": "standalone"}), now),
    )

    # PM copies
    await db.execute("INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (1, 501, 4001)")
    await db.execute("INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (3, 502, 4003)")

    # Channel copies across all 4 tiers (public_open, private_storage, standby_1, standby_2)
    channels = [-10010, -10020, -10030, -10040]
    for pnum in (1, 2, 3):
        for idx, cid in enumerate(channels):
            await db.execute(
                "INSERT INTO ChannelCopies (post_num, channel_id, message_id) VALUES (?, ?, ?)",
                (pnum, cid, pnum * 100 + idx),
            )

    spawned = []
    with patch.object(post_helpers, "GLOBAL_BOTS", {"b": bot, "test": bot}), \
         patch.object(post_helpers, "spawn_task", side_effect=lambda coro: spawned.append(coro)):
        deleted_count = await delete_user_posts(bot, 123, 60, "b")
        for c in spawned:
            await c

    assert deleted_count == 3

    async with db.execute("SELECT post_num FROM Posts WHERE post_num IN (1, 2, 3)") as cur:
        assert await cur.fetchall() == []
    async with db.execute("SELECT channel_id, message_id FROM ChannelCopies WHERE post_num IN (1, 2, 3)") as cur:
        assert await cur.fetchall() == []
    async with db.execute("SELECT thread_id FROM Threads WHERE thread_id = '1'") as cur:
        assert await cur.fetchall() == []

    deleted_calls = {
        (call.kwargs.get("chat_id") or call.args[0], call.kwargs.get("message_id") or call.args[1])
        for call in bot.delete_message.call_args_list
    }
    for pnum in (1, 2, 3):
        for idx, cid in enumerate(channels):
            assert (cid, pnum * 100 + idx) in deleted_calls
    assert (501, 4001) in deleted_calls
    assert (502, 4003) in deleted_calls


@pytest.mark.asyncio
async def test_unified_single_post_deletion_across_all_archive_tiers(isolated_test_db):
    """1-click delete_single_post and archive_manager.delete_post_from_all_channels wipe all linked channels."""
    db = isolated_test_db
    bot = AsyncMock()
    bot.id = 202
    bot.delete_message = AsyncMock(return_value=True)

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (7777, 'b', 456, ?, ?)",
        (json.dumps({"type": "text", "text": "bad content"}), time.time()),
    )
    tier_channels = [-100111, -100222, -100333, -100444]
    for i, cid in enumerate(tier_channels):
        await db.execute(
            "INSERT INTO ChannelCopies (post_num, channel_id, message_id) VALUES (7777, ?, ?)",
            (cid, 8000 + i),
        )

    res = await archive_manager.delete_post_from_all_channels(
        7777,
        bots={"b": bot},
        delete_db_copies=True,
    )
    assert res["total_copies"] == 4
    assert res["deleted"] == 4
    assert res["failed"] == 0
    assert set(res["channels"]) == set(tier_channels)

    async with db.execute("SELECT * FROM ChannelCopies WHERE post_num = 7777") as cur:
        assert await cur.fetchall() == []
