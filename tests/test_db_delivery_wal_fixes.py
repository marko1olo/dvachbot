"""Regression tests for DeliveryQueue timeouts/logging, WAL spin/limit, tie-breakers, and reschedule_mirror_task."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.database as db_mod
import common.db_pool as db_pool_mod
import delivery_manager as dm_mod
from shared_state import BroadcastConfig, board_data, current_deliveries, weekly_active_users


@pytest.mark.asyncio
async def test_reschedule_mirror_task_handles_get_pool_exception_without_unbound_local(capsys):
    db_pool_mod.db_lock = db_pool_mod.LazyLock()
    with patch.object(db_pool_mod, "get_pool", AsyncMock(side_effect=RuntimeError("pool unavailable"))):
        await db_mod.reschedule_mirror_task(task_id=42, attempt=1)

    out = capsys.readouterr().out
    assert "RuntimeError: pool unavailable" in out
    assert not db_pool_mod.db_lock.locked()


@pytest.mark.asyncio
async def test_reschedule_mirror_task_retries_operational_error_on_get_pool_without_unbound_local():
    db_pool_mod.db_lock = db_pool_mod.LazyLock()
    fake_db = MagicMock()
    fake_db.execute = AsyncMock()
    pool_mock = AsyncMock(side_effect=[sqlite3.OperationalError("database is locked"), fake_db])

    with (
        patch.object(db_pool_mod, "get_pool", pool_mock),
        patch.object(db_mod, "db_sleep", AsyncMock()),
    ):
        await db_mod.reschedule_mirror_task(task_id=7, attempt=0)

    assert pool_mock.await_count == 2
    executed_sql = [call.args[0] for call in fake_db.execute.await_args_list]
    assert "BEGIN IMMEDIATE" in executed_sql
    assert any("UPDATE MirrorQueue" in sql for sql in executed_sql)
    assert "COMMIT" in executed_sql
    assert "ROLLBACK" not in executed_sql


@pytest.mark.asyncio
async def test_reschedule_mirror_task_rolls_back_when_update_fails(capsys):
    db_pool_mod.db_lock = db_pool_mod.LazyLock()
    executed_sql = []

    async def fake_execute(sql, *_args):
        executed_sql.append(sql)
        if "UPDATE MirrorQueue" in sql:
            raise RuntimeError("boom update")

    fake_db = MagicMock()
    fake_db.execute = AsyncMock(side_effect=fake_execute)

    with patch.object(db_pool_mod, "get_pool", AsyncMock(return_value=fake_db)):
        await db_mod.reschedule_mirror_task(task_id=9, attempt=0)

    assert executed_sql == ["BEGIN IMMEDIATE", "UPDATE MirrorQueue SET attempts = ?, next_run_at = ? WHERE id = ?", "ROLLBACK"]
    out = capsys.readouterr().out
    assert "RuntimeError: boom update" in out


@pytest.mark.asyncio
async def test_chat_and_feed_queries_deterministic_tie_breaker_on_equal_timestamp(isolated_test_db):
    same_ts = 1700001234.0
    p1 = await db_mod.create_post(101, "b", {"type": "text", "text": "one"}, timestamp=same_ts, stream="ru")
    p2 = await db_mod.create_post(102, "b", {"type": "text", "text": "two"}, timestamp=same_ts, stream="ru")
    p3 = await db_mod.create_post(103, "b", {"type": "text", "text": "three"}, timestamp=same_ts, stream="ru")
    assert p1 is not None and p2 is not None and p3 is not None
    assert p1 < p2 < p3

    board_chat = await db_mod.get_chat_posts_for_board("b", offset=0, stream="ru")
    board_ids = [p["id"] for p in board_chat if p["id"] in (p1, p2, p3)]
    assert board_ids == [p3, p2, p1]

    global_chat = await db_mod.get_global_chat_posts(page=1, page_size=20)
    global_ids = [p["id"] for p in global_chat if p["id"] in (p1, p2, p3)]
    assert global_ids == [p3, p2, p1]

    recent = await db_mod.get_recent_posts_global(limit=20)
    recent_ids = [p["id"] for p in recent if p["id"] in (p1, p2, p3)]
    assert recent_ids == [p3, p2, p1]

    # Media posts tie-breaker
    db = await db_pool_mod.get_pool()
    for idx, pnum in enumerate((p1, p2, p3)):
        await db.execute(
            "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'image', ?)",
            (pnum, f"fid_tie_{idx}"),
        )
    media_posts = await db_mod.get_board_media_posts("b", page=1, page_size=20, stream="ru")
    media_ids = [p["id"] for p in media_posts if p["id"] in (p1, p2, p3)]
    assert media_ids == [p3, p2, p1]

    # Thread replies tie-breaker (ASC)
    op = await db_mod.create_post(100, "b", {"type": "text", "text": "op"}, timestamp=same_ts - 10, stream="ru")
    assert op is not None
    await db_mod.create_thread(str(op), "b", 100, "title", same_ts - 10, stream="ru")
    r1 = await db_mod.create_post(101, "b", {"type": "text", "text": "r1"}, timestamp=same_ts, thread_id_from_bot=str(op), stream="ru")
    r2 = await db_mod.create_post(102, "b", {"type": "text", "text": "r2"}, timestamp=same_ts, thread_id_from_bot=str(op), stream="ru")
    assert r1 is not None and r2 is not None
    assert r1 < r2
    res = await db_mod.get_thread_by_op_post(op)
    assert res is not None
    _, replies = res
    reply_ids = [r["post_num"] for r in replies if r["post_num"] in (r1, r2)]
    assert reply_ids == [r1, r2]


@pytest.mark.asyncio
async def test_delivery_queue_timeout_logs_exception_type_and_does_not_hold_outer_lock(capsys):
    db_pool_mod.db_lock = db_pool_mod.LazyLock()
    lock_held_in_get_pool = []

    async def slow_get_pool():
        lock_held_in_get_pool.append(db_pool_mod.db_lock.locked())
        raise TimeoutError()

    with patch.object(db_pool_mod, "get_pool", side_effect=slow_get_pool):
        upsert_res = await db_mod.upsert_delivery_queue_item("b", 500, [1, 2], {"type": "text", "text": "x"})
        delete_res = await db_mod.delete_delivery_queue_item(123)

    assert upsert_res is None
    assert delete_res is False
    assert lock_held_in_get_pool == [False, False]

    out = capsys.readouterr().out
    assert "DeliveryQueue upsert failed for #500: TimeoutError:" in out
    assert "DeliveryQueue delete failed id=123: TimeoutError:" in out

    # Also test outer asyncio.timeout() path producing empty-message TimeoutError()
    async def outer_timeout_get_pool():
        await asyncio.sleep(0.05)
        raise TimeoutError()

    real_timeout = asyncio.timeout
    with (
        patch.object(db_pool_mod, "get_pool", side_effect=outer_timeout_get_pool),
        patch.object(db_mod.asyncio, "timeout", side_effect=lambda _s: real_timeout(0.01)),
    ):
        assert await db_mod.upsert_delivery_queue_item("b", 501, [1], {"type": "text", "text": "y"}) is None
        assert await db_mod.delete_delivery_queue_item(124) is False

    out2 = capsys.readouterr().out
    assert "DeliveryQueue upsert timeout / error for #501: TimeoutError()" in out2
    assert "DeliveryQueue delete timeout / error for id=124: TimeoutError()" in out2


@pytest.mark.asyncio
async def test_delivery_queue_upsert_and_delete_roundtrip(isolated_test_db):
    pnum = await db_mod.create_post(101, "b", {"type": "text", "text": "hello"}, timestamp=1700001234.0, stream="ru")
    assert pnum is not None
    item_id = await db_mod.upsert_delivery_queue_item(
        board_id="b",
        post_num=pnum,
        recipients=[10, 20, 30],
        content={"type": "text", "text": "hello"},
        delivery_phase="passive",
        original_recipients=30,
    )
    assert isinstance(item_id, int) and item_id > 0

    same_id = await db_mod.upsert_delivery_queue_item(
        board_id="b",
        post_num=pnum,
        recipients=[20, 30],
        content={"type": "text", "text": "hello updated"},
        delivery_phase="passive",
        original_recipients=30,
    )
    assert same_id == item_id
    assert await db_mod.delete_delivery_queue_item(item_id) is True


@pytest.mark.asyncio
async def test_get_pool_sets_journal_size_limit_pragma(monkeypatch):
    monkeypatch.setenv("BOT_SQLITE_JOURNAL_SIZE_LIMIT_BYTES", "16777216")
    db_pool_mod._db_connection = None
    db_pool_mod._reconnect_lock = db_pool_mod.LazyLock()
    db_pool_mod.db_lock = db_pool_mod.LazyLock()
    mock_conn = AsyncMock()
    with patch.object(db_pool_mod.aiosqlite, "connect", AsyncMock(return_value=mock_conn)):
        pool = await db_pool_mod.get_pool()

    assert pool is mock_conn
    pragmas = [call.args[0] for call in mock_conn.execute.await_args_list]
    assert "PRAGMA journal_size_limit = 16777216;" in pragmas


@pytest.mark.asyncio
async def test_sqlite_wal_checkpoint_task_cooldown_prevents_spin_on_unchanged_large_wal():
    mock_db = MagicMock()
    wal_sizes = [30.0, 30.0, 30.0, 30.0, 36.0]
    size_idx = 0
    ckpt_calls = 0

    def fake_wal_mb():
        nonlocal size_idx
        val = wal_sizes[min(size_idx, len(wal_sizes) - 1)]
        size_idx += 1
        return val

    async def fake_run_ckpt(_db, mode="PASSIVE", timeout=5.0, skip_if_busy=False):
        nonlocal ckpt_calls
        ckpt_calls += 1
        return True, (0, 12, 12)

    sleep_calls = 0

    async def fake_sleep(_delay):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 5:
            raise asyncio.CancelledError()

    with (
        patch.object(db_pool_mod, "get_pool", AsyncMock(return_value=mock_db)),
        patch.object(db_pool_mod, "_get_wal_size_mb", side_effect=fake_wal_mb),
        patch.object(db_pool_mod, "run_wal_checkpoint", side_effect=fake_run_ckpt),
        patch.object(db_pool_mod.asyncio, "sleep", side_effect=fake_sleep),
    ):
        await db_pool_mod.sqlite_wal_checkpoint_task(interval_seconds=600, checkpoint_timeout=5.0, large_wal_mb=20.0)

    # First tick triggers PASSIVE (30.0 MB); next 3 ticks (still 30.0 MB) are cooled down; 5th tick (+6 MB -> 36.0 MB) triggers again.
    assert ckpt_calls == 2


@pytest.mark.asyncio
async def test_message_delivery_task_skips_redundant_deferred_upsert_when_unchanged():
    board_id = "test_skip_dup_upsert"
    board_data[board_id] = {"users": {"banned": set()}, "user_state": {}, "user_settings": {}}
    weekly_active_users[board_id] = {1}
    q = asyncio.Queue()
    msg_data = {
        "post_num": 88001,
        "content": {"type": "text", "text": "unchanged text", "archive_skip": True},
        "recipients": {1, 2, 3, 4, 5},
        "delivery_phase": "full",
        "board_id": board_id,
    }
    fake_results = MagicMock()
    fake_results.__len__.return_value = 1
    fake_results.remaining_recipients = set()
    fake_results.interrupted_reason = None
    fake_results.stats = {"success": 1, "priority_recipients": 1, "passive_recipients": 0, "errors": 0, "blocks": 0}

    persist_mock = AsyncMock(return_value=555)
    task = dm_mod.MessageDeliveryTask("Worker-test", board_id, MagicMock(), q, msg_data)
    try:
        with (
            patch.object(dm_mod, "PRIORITY_SPLIT_MIN_PASSIVE", 1),
            patch.object(dm_mod, "PRIORITY_DELIVERY_ENABLED", True),
            patch.object(dm_mod, "_persist_durable_delivery_item", persist_mock),
            patch.object(dm_mod, "send_message_to_users", AsyncMock(return_value=fake_results)),
        ):
            await task.process()

        assert persist_mock.await_count == 1
        assert persist_mock.await_args_list[0].args[2] == "planned_before_send"
        passive_item = q.get_nowait()
        assert passive_item["durable_delivery_id"] == 555
    finally:
        board_data.pop(board_id, None)
        weekly_active_users.pop(board_id, None)
        current_deliveries.pop(board_id, None)


@pytest.mark.asyncio
async def test_message_delivery_task_updates_deferred_upsert_when_content_changes():
    board_id = "test_update_on_change"
    board_data[board_id] = {"users": {"banned": set()}, "user_state": {}, "user_settings": {}}
    weekly_active_users[board_id] = {1}
    q = asyncio.Queue()
    content = {"type": "photo", "text": "", "archive_skip": True}
    msg_data = {
        "post_num": 88002,
        "content": content,
        "recipients": {1, 2, 3, 4, 5},
        "delivery_phase": "full",
        "board_id": board_id,
    }
    fake_results = MagicMock()
    fake_results.__len__.return_value = 1
    fake_results.remaining_recipients = set()
    fake_results.interrupted_reason = None
    fake_results.stats = {"success": 1, "priority_recipients": 1, "passive_recipients": 0, "errors": 0, "blocks": 0}

    async def fake_send(_cfg: BroadcastConfig):
        content["file_id"] = "AgAC_newly_uploaded"
        return fake_results

    persist_mock = AsyncMock(return_value=777)
    task = dm_mod.MessageDeliveryTask("Worker-test", board_id, MagicMock(), q, msg_data)
    try:
        with (
            patch.object(dm_mod, "PRIORITY_SPLIT_MIN_PASSIVE", 1),
            patch.object(dm_mod, "PRIORITY_DELIVERY_ENABLED", True),
            patch.object(dm_mod, "_persist_durable_delivery_item", persist_mock),
            patch.object(dm_mod, "send_message_to_users", side_effect=fake_send),
        ):
            await task.process()

        reasons = [call.args[2] for call in persist_mock.await_args_list]
        assert reasons == ["planned_before_send", "deferred_after_send"]
    finally:
        board_data.pop(board_id, None)
        weekly_active_users.pop(board_id, None)
        current_deliveries.pop(board_id, None)


@pytest.mark.asyncio
async def test_run_wal_checkpoint_never_interrupts_shared_conn_on_timeout():
    """Shared _db_connection must never receive sqlite3.interrupt() from a checkpoint timeout."""
    orig_conn = db_pool_mod._db_connection
    orig_db_name = db_pool_mod.DB_NAME
    mock_conn = MagicMock()
    raw_conn = MagicMock()
    raw_conn.interrupt = MagicMock()
    mock_conn._conn = raw_conn

    class _HangCtx:
        async def __aenter__(self):
            await asyncio.sleep(5.0)
            return MagicMock()

        async def __aexit__(self, *args):
            pass

    mock_conn.execute = MagicMock(return_value=_HangCtx())
    try:
        db_pool_mod._db_connection = mock_conn
        db_pool_mod.DB_NAME = ":memory:"
        ok, row = await db_pool_mod.run_wal_checkpoint(mock_conn, mode="PASSIVE", timeout=0.05, skip_if_busy=True)
        assert ok is False
        assert row is None
        raw_conn.interrupt.assert_not_called()
        assert not db_pool_mod._get_wal_checkpoint_lock().locked()
    finally:
        db_pool_mod._db_connection = orig_conn
        db_pool_mod.DB_NAME = orig_db_name


@pytest.mark.asyncio
async def test_private_wal_checkpoint_leaves_open_cursor_healthy(tmp_path):
    """File-backed shared connection runs WAL checkpoint on an isolated conn without poisoning open cursors."""
    db_file = str(tmp_path / "priv_ckpt.db")
    orig_conn = db_pool_mod._db_connection
    orig_db_name = db_pool_mod.DB_NAME
    try:
        db_pool_mod.DB_NAME = db_file
        db_pool_mod._db_connection = None
        conn = await db_pool_mod.get_pool()
        await conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT);")
        await conn.executemany("INSERT INTO items (val) VALUES (?)", [(f"v{i}",) for i in range(10)])

        # Keep an open unfinalized cursor on the shared connection
        cur = await conn.execute("SELECT id, val FROM items")
        first = await cur.fetchone()
        assert first is not None
        try:
            ok, row = await db_pool_mod.run_wal_checkpoint(conn, mode="PASSIVE", timeout=2.0, skip_if_busy=True)
            assert ok is True
            assert row is not None
            # Shared connection remains completely healthy
            cur2 = await conn.execute("SELECT COUNT(*) FROM items")
            assert (await cur2.fetchone())[0] == 10
            await cur2.close()
        finally:
            await cur.close()
    finally:
        if db_pool_mod._db_connection is not None:
            await db_pool_mod.close_pool()
        db_pool_mod._db_connection = orig_conn
        db_pool_mod.DB_NAME = orig_db_name


@pytest.mark.asyncio
async def test_sticky_interrupted_shared_conn_auto_recycles_on_db_transaction(tmp_path):
    """Reproduces open cursor + raw_conn.interrupt() sticky wedge and verifies db_transaction self-heals."""
    db_file = str(tmp_path / "recycle_intr.db")
    orig_conn = db_pool_mod._db_connection
    orig_db_name = db_pool_mod.DB_NAME
    try:
        db_pool_mod.DB_NAME = db_file
        db_pool_mod._db_connection = None
        old_conn = await db_pool_mod.get_pool()
        await old_conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT);")
        await old_conn.executemany("INSERT INTO t (v) VALUES (?)", [(f"r{i}",) for i in range(5)])

        # Reproduce sticky SQLite OperationalError: interrupted via unclosed cursor
        abandoned_cur = await old_conn.execute("SELECT v FROM t")
        await abandoned_cur.fetchone()
        old_conn._conn.interrupt()

        with pytest.raises(Exception, match="interrupted"):
            await old_conn.execute("ROLLBACK")

        # db_transaction detects interrupted during reset_orphaned_transaction and recycles the connection
        async with db_pool_mod.db_transaction() as healed_conn:
            assert healed_conn is not old_conn
            await healed_conn.execute("INSERT INTO t (v) VALUES ('recovered')")

        verify_conn = await db_pool_mod.get_pool()
        assert verify_conn is not old_conn
        async with verify_conn.execute("SELECT COUNT(*) FROM t") as c:
            assert (await c.fetchone())[0] == 6
        with pytest.raises(ValueError, match="Connection closed"):
            await abandoned_cur.close()
        del abandoned_cur
    finally:
        if db_pool_mod._db_connection is not None:
            await db_pool_mod.close_pool()
        db_pool_mod._db_connection = orig_conn
        db_pool_mod.DB_NAME = orig_db_name
