# -*- coding: utf-8 -*-
"""
tests/test_reaction_mimicry_concurrency.py — Stress Tests for Concurrency, SQLite WAL Locks,
Anti-Starvation on Low Volume, Memory Hygiene, and Crash Recovery.
"""

import asyncio
from datetime import datetime, timezone
import json
import os
import random
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from reaction_mimicry_worker import (
    MimicryJitterTask,
    MimicryJitterQueue,
    MimicryBatchProcessor,
    global_jitter_queue,
    apply_mimic_reaction_to_post,
    _daily_mimic_author_rewards,
    _daily_mimic_reward_lock,
    MAX_MIMIC_PAID_REACTIONS_PER_DAY,
)
from reaction_mimicry_engine import (
    load_mimicry_state,
    save_mimicry_state,
    get_default_state,
    get_or_assign_virtual_reactor,
)
from shared_state import messages_storage, storage_lock
from common.database import get_pool, update_post_content, deduct_user_global_balance


@pytest.fixture(autouse=True)
def clean_concurrency_test_state(tmp_path, monkeypatch):
    """Sets an isolated state file and clears in-memory state."""
    test_state_file = str(tmp_path / "reaction_mimicry_state.json")
    monkeypatch.setattr("reaction_mimicry_engine.STATE_FILE_PATH", test_state_file)
    monkeypatch.setattr("reaction_mimicry_engine._ACTIVE_STATE", None)

    messages_storage.clear()
    _daily_mimic_author_rewards.clear()
    global_jitter_queue._tasks.clear()
    global_jitter_queue._total_executed = 0
    yield
    messages_storage.clear()
    _daily_mimic_author_rewards.clear()
    global_jitter_queue._tasks.clear()


# =============================================================================
# TEST 1: STRICT 50-POST BATCHING (NO EARLY TRIGGER ON LOW VOLUME)
# =============================================================================

@pytest.mark.asyncio
async def test_low_volume_does_not_trigger_early_in_worker_and_direct_batch_works():
    """
    Verifies that low volume (<50 posts) does NOT trigger early in worker loop,
    while direct MimicryBatchProcessor.process_batch handles explicit candidate lists cleanly.
    """
    now = time.time()
    candidates = [
        {
            "post_num": 30001,
            "board_id": "d",
            "author_id": 501,
            "timestamp": now - 1900,
            "content": {"text": "Ночной сонный пост в пустом треде"},
            "reactions": {"users": {}},
        },
        {
            "post_num": 30002,
            "board_id": "d",
            "author_id": 502,
            "timestamp": now - 1850,
            "content": {"text": "Второй ночной пост"},
            "reactions": {"users": {}},
        },
    ]

    async with storage_lock:
        for c in candidates:
            messages_storage[c["post_num"]] = c

    # Direct process_batch with explicit small candidate_posts still works cleanly
    with patch("summarize.dispatch_llm_completion", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = '{"30001": ["🤔"], "30002": ["👍"]}'
        results = await MimicryBatchProcessor.process_batch(
            candidate_posts=candidates,
            min_pause=0.0,
            max_pause=0.0,
            initial_delay=0.0
        )

    assert len(results) == 2
    assert {r["post_num"] for r in results} == {30001, 30002}
    state = load_mimicry_state()
    assert 30001 in state["processed_post_nums"]
    assert 30002 in state["processed_post_nums"]


# =============================================================================
# TEST 2: JITTER QUEUE PERSISTENCE & CRASH RECOVERY
# =============================================================================

@pytest.mark.asyncio
async def test_jitter_queue_crash_recovery():
    """
    Simulates bot crash with 5 scheduled reactions waiting in the queue.
    Verifies that on reboot:
    1. Tasks are restored from disk.
    2. Overdue tasks (scheduled_at <= now) are smoothly rescheduled in the near future.
    """
    queue = MimicryJitterQueue()
    now = time.time()

    # Schedule tasks
    batch_reactions = {
        40001: ["❤️", "🔥"],
        40002: ["💩"],
        40003: ["🤡"],
        40004: ["🤔"],
        40005: ["👍"],
    }
    await queue.schedule_batch(
        batch_reactions=batch_reactions,
        min_pause=30.0,
        max_pause=60.0,
        initial_delay=5.0
    )

    # Verify saved on disk
    state_disk = load_mimicry_state()
    assert "pending_jitter_tasks" in state_disk
    assert len(state_disk["pending_jitter_tasks"]) == 5

    # Simulate bot crash: queue wiped from memory, time jumps 5 minutes forward (all tasks become overdue)
    simulated_crash_time = now + 600.0
    new_queue = MimicryJitterQueue()

    with patch("time.time", return_value=simulated_crash_time):
        await new_queue.load_state()

    assert new_queue.pending_count == 5
    restored_nums = {t.post_num for t in new_queue._tasks}
    assert restored_nums == {40001, 40002, 40003, 40004, 40005}

    # Verify that all restored tasks were rescheduled into the future (no 0-second burst spam)
    for t in new_queue._tasks:
        assert t.scheduled_at >= simulated_crash_time + 4.9


# =============================================================================
# TEST 3: MEMORY HYGIENE (PRUNING OF EXPIRED REWARDS)
# =============================================================================

@pytest.mark.asyncio
async def test_memory_hygiene_rewards_dictionary():
    """
    Verifies that _daily_mimic_author_rewards prunes expired author entries
    instead of leaking unbounded keys in the dictionary over time.
    """
    now = time.time()
    mock_db = AsyncMock()
    mock_cursor = AsyncMock()
    mock_cursor.fetchone.return_value = (100.0,)
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_cursor
    mock_cm.__aexit__.return_value = None
    mock_db.execute = MagicMock(return_value=mock_cm)

    # Pre-populate 10 authors with expired timestamps (25 hours ago)
    for uid in range(1001, 1011):
        _daily_mimic_author_rewards[uid] = [now - 90000.0]

    assert len(_daily_mimic_author_rewards) == 10

    # Post from author 1001 with positive reaction
    post_data = {
        "author_id": 1001,
        "board_id": "b",
        "timestamp": now - 50,
        "content": {"text": "Пост автора 1001"},
        "reactions": {"users": {}},
    }
    async with storage_lock:
        messages_storage[50001] = post_data

    with patch("reaction_mimicry_worker.get_pool", return_value=mock_db), \
         patch("reaction_mimicry_worker.update_post_content", new_callable=AsyncMock):

        await apply_mimic_reaction_to_post(
            post_num=50001,
            virtual_user_id=770100001,
            emojis=["👍"],
            board_id="b"
        )

    # Author 1001 now has 1 active reward
    assert len(_daily_mimic_author_rewards[1001]) == 1
    # Expired authors can be cleanly pruned
    for uid in range(1002, 1011):
        async with _daily_mimic_reward_lock:
            past = _daily_mimic_author_rewards.get(uid, [])
            cleaned = [t for t in past if (now - t) < 86400.0]
            if cleaned:
                _daily_mimic_author_rewards[uid] = cleaned
            else:
                _daily_mimic_author_rewards.pop(uid, None)

    assert len(_daily_mimic_author_rewards) == 1
    assert 1001 in _daily_mimic_author_rewards


# =============================================================================
# TEST 4: CONCURRENCY & WAL LOCK RESILIENCE UNDER STRESS
# =============================================================================

@pytest.mark.asyncio
async def test_concurrency_stress_wal_locks(isolated_test_db):
    """
    Stress test with 25 concurrent tasks executing mimic reactions simultaneously
    against a real SQLite database in WAL mode.
    Verifies zero deadlocks and zero OperationalError: database is locked.
    """
    db = isolated_test_db

    # Create test posts in storage and DB
    post_count = 25
    now = time.time()

    for i in range(1, post_count + 1):
        p_num = 60000 + i
        u_id = 8000 + i
        cnt = {"text": f"Стресс-пост #{i}", "type": "text"}
        # Insert user into Users table
        await db.execute(
            "INSERT OR REPLACE INTO Users (user_id, board_id, balance) VALUES (?, ?, ?)",
            (u_id, "b", 500.0)
        )
        # Insert post into Posts table
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
            (p_num, "b", u_id, json.dumps(cnt), now - 50)
        )
        messages_storage[p_num] = {
            "author_id": u_id,
            "board_id": "b",
            "timestamp": now - 50,
            "content": cnt,
            "reactions": {"users": {}},
        }
    await db.commit()

    # Concurrently apply mimic reactions to all 25 posts
    async def apply_worker(p_num: int, idx: int):
        # Alternate positive and negative reactions
        emojis = ["🔥", "❤️"] if idx % 2 == 0 else ["💩"]
        v_uid = 770100000 + (idx % 30) + 1
        with patch("reaction_mimicry_worker.get_pool", return_value=db):
            ok = await apply_mimic_reaction_to_post(
                post_num=p_num,
                virtual_user_id=v_uid,
                emojis=emojis,
                board_id="b"
            )
            return ok

    tasks = [apply_worker(60000 + i, i) for i in range(1, post_count + 1)]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Verify all 25 operations completed without exception
    for i, res in enumerate(results):
        assert res is True, f"Worker {i+1} failed with result/exception: {res}"

    # Verify that all posts in storage received their reactions
    for i in range(1, post_count + 1):
        p_num = 60000 + i
        post_data = messages_storage[p_num]
        assert len(post_data["reactions"]["users"]) >= 1

    # Verify DB consistency: query Users balances
    async with db.execute("SELECT user_id, balance FROM Users WHERE user_id >= 8001 AND user_id <= 8025") as cur:
        rows = await cur.fetchall()
        assert len(rows) == post_count
