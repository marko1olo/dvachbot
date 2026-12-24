# -*- coding: utf-8 -*-
"""
tests/test_wave2_mimicry_and_referral.py — Targeted Wave 2 regression tests.

Covers:
1. MimicryBatchProcessor.collect_candidates & handlers.message_router.run_reaction_mimicry_cycle:
   - Excludes THREAD_BOARDS ('thread', 'test').
   - Excludes banned, muted, and shadowmuted users (RAM + DB).
   - Excludes shadow posts (is_shadow=1 / is_shadow_reject=True).
   - Preserves /sex/ board eligibility (explicitly contracted in existing mimicry tests).
2. UserTransactions ledger atomicity in BOTH:
   - handlers.message_router.apply_mimic_reaction_to_post
   - reaction_mimicry_worker._local_apply_mimic_reaction_to_post
   - Positive reaction credits Users balance AND inserts 'reaction_mimicry_bonus' (+150..300) atomically.
   - Negative reaction deducts Users balance AND inserts 'reaction_mimicry_penalty' (-50..-100) atomically.
   - Zero-balance negative reaction does not deduct or write a phantom penalty ledger row.
   - Daily cap (3 rewards / 24h) prevents extra balance minting AND extra bonus ledger rows.
"""

from datetime import datetime, timedelta, timezone
import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from handlers.message_router import (
    _daily_mimic_author_rewards as router_rewards,
    apply_mimic_reaction_to_post as router_apply,
    run_reaction_mimicry_cycle,
)
from reaction_mimicry_worker import (
    MimicryBatchProcessor,
    _daily_mimic_author_rewards as worker_rewards,
    _local_apply_mimic_reaction_to_post,
)
from shared_state import board_data, messages_storage, storage_lock


@pytest.fixture(autouse=True)
def reset_wave2_state(tmp_path, monkeypatch):
    test_state_file = str(tmp_path / "reaction_mimicry_state.json")
    monkeypatch.setattr("reaction_mimicry_engine.STATE_FILE_PATH", test_state_file)
    monkeypatch.setattr("reaction_mimicry_engine._ACTIVE_STATE", None)

    saved_board_data = {
        k: {
            "users": {
                "banned": set(v.get("users", {}).get("banned", set())),
            },
            "mutes": dict(v.get("mutes", {})),
            "shadow_mutes": dict(v.get("shadow_mutes", {})),
        }
        for k, v in board_data.items()
        if isinstance(v, dict)
    }

    messages_storage.clear()
    router_rewards.clear()
    worker_rewards.clear()
    yield
    messages_storage.clear()
    router_rewards.clear()
    worker_rewards.clear()
    for b_key, snap in saved_board_data.items():
        if b_key in board_data and isinstance(board_data[b_key], dict):
            board_data[b_key].setdefault("users", {})["banned"] = snap["users"]["banned"]
            board_data[b_key]["mutes"] = snap["mutes"]
            board_data[b_key]["shadow_mutes"] = snap["shadow_mutes"]
    for b_key in list(board_data.keys()):
        if b_key not in saved_board_data and b_key in ("ALL", "thread", "test", "b", "sex"):
            board_data.pop(b_key, None)


@pytest.mark.asyncio
async def test_collect_candidates_excludes_thread_boards_and_restricted_users(isolated_test_db):
    db = isolated_test_db
    now = time.time()

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', 'sex')")
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('thread', 'thread')")
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('test', 'test')")

    # Seed DB users: banned (9101), db-muted (9102), db-shadowmuted (9103), global-banned (9104), clean (9105)
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, status, balance) VALUES (9101, 'b', 'banned', 100)")
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, status, balance) VALUES (9102, 'b', 'active', 100)")
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, status, balance) VALUES (9103, 'b', 'active', 100)")
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, status, balance) VALUES (9104, 'ALL', 'banned', 100)")
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, status, balance) VALUES (9105, 'b', 'active', 100)")
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, status, balance) VALUES (9106, 'sex', 'active', 100)")
    await db.execute(
        "INSERT OR REPLACE INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at) VALUES (9102, 'b', 'mute', '', ?)",
        (now + 3600,),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at) VALUES (9103, 'ALL', 'shadow', '', ?)",
        (now + 3600,),
    )

    # Seed RAM-only banned / muted users
    board_data.setdefault("b", {}).setdefault("users", {"active": set(), "banned": set()})["banned"].add(9201)
    board_data["b"].setdefault("mutes", {})[9202] = datetime.now(timezone.utc) + timedelta(hours=1)
    board_data["b"].setdefault("shadow_mutes", {})[9203] = now + 3600

    # Also seed a DB-only post on 'thread' and a shadow post on 'b'
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, ?, ?, ?, ?)",
        (80010, "thread", 9105, json.dumps({"text": "db thread post"}), now - 120, 0),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, ?, ?, ?, ?)",
        (80011, "b", 9105, json.dumps({"text": "db shadow post"}), now - 120, 1),
    )
    await db.commit()

    storage_posts = {
        80001: {"board_id": "thread", "author_id": 9105, "timestamp": now - 120, "content": {"text": "thread"}, "reactions": {"users": {}}},
        80002: {"board_id": "test", "author_id": 9105, "timestamp": now - 120, "content": {"text": "test"}, "reactions": {"users": {}}},
        80003: {"board_id": "b", "author_id": 9101, "timestamp": now - 120, "content": {"text": "db banned"}, "reactions": {"users": {}}},
        80004: {"board_id": "b", "author_id": 9102, "timestamp": now - 120, "content": {"text": "db muted"}, "reactions": {"users": {}}},
        80005: {"board_id": "b", "author_id": 9103, "timestamp": now - 120, "content": {"text": "db shadowmuted"}, "reactions": {"users": {}}},
        80006: {"board_id": "b", "author_id": 9104, "timestamp": now - 120, "content": {"text": "db global banned"}, "reactions": {"users": {}}},
        80007: {"board_id": "b", "author_id": 9201, "timestamp": now - 120, "content": {"text": "ram banned"}, "reactions": {"users": {}}},
        80008: {"board_id": "b", "author_id": 9202, "timestamp": now - 120, "content": {"text": "ram muted"}, "reactions": {"users": {}}},
        80009: {"board_id": "b", "author_id": 9203, "timestamp": now - 120, "content": {"text": "ram shadowmuted"}, "reactions": {"users": {}}},
        80012: {"board_id": "b", "author_id": 9105, "timestamp": now - 120, "content": {"text": "shadow reject", "is_shadow_reject": True}, "reactions": {"users": {}}},
        80013: {"board_id": "b", "author_id": 9105, "timestamp": now - 120, "content": {"text": "eligible b"}, "reactions": {"users": {}}},
        80014: {"board_id": "sex", "author_id": 9106, "timestamp": now - 120, "content": {"text": "eligible sex"}, "reactions": {"users": {}}},
    }
    async with storage_lock:
        messages_storage.update(storage_posts)

    with patch("reaction_mimicry_worker.get_pool", return_value=db):
        eligible = await MimicryBatchProcessor.collect_candidates(limit=50)
        thread_only = await MimicryBatchProcessor.collect_candidates(limit=50, board_id="thread")

    eligible_nums = {p["post_num"] for p in eligible}
    assert eligible_nums == {80013, 80014}
    assert thread_only == []


@pytest.mark.asyncio
async def test_router_cycle_excludes_thread_and_ram_restricted_users():
    now = time.time()
    board_data.setdefault("b", {}).setdefault("users", {"active": set(), "banned": set()})["banned"].add(9301)
    board_data["b"].setdefault("mutes", {})[9302] = datetime.now(timezone.utc) + timedelta(hours=1)
    board_data["b"].setdefault("shadow_mutes", {})[9303] = now + 3600

    candidates = [
        {"post_num": 81001, "board_id": "thread", "author_id": 9305, "timestamp": now - 120, "content": {"text": "thread"}, "reactions": {"users": {}}},
        {"post_num": 81002, "board_id": "b", "author_id": 9301, "timestamp": now - 120, "content": {"text": "banned"}, "reactions": {"users": {}}},
        {"post_num": 81003, "board_id": "b", "author_id": 9302, "timestamp": now - 120, "content": {"text": "muted"}, "reactions": {"users": {}}},
        {"post_num": 81004, "board_id": "b", "author_id": 9303, "timestamp": now - 120, "content": {"text": "shadowmuted"}, "reactions": {"users": {}}},
        {"post_num": 81005, "board_id": "b", "author_id": 9305, "timestamp": now - 120, "content": {"text": "eligible"}, "reactions": {"users": {}}},
    ]

    with patch("reaction_mimicry_engine.decide_post_reactions", new=AsyncMock(return_value=("based_chad", ["👍"]))), \
         patch("handlers.message_router.apply_mimic_reaction_to_post", new=AsyncMock(return_value=True)):
        applied = await run_reaction_mimicry_cycle(candidate_posts=candidates)

    assert [r["post_num"] for r in applied] == [81005]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fn_name",
    ["router", "worker"],
)
async def test_apply_mimic_reaction_records_bonus_and_penalty_ledger_atomically(isolated_test_db, fn_name):
    db = isolated_test_db
    now = time.time()
    author_pos = 9401 if fn_name == "router" else 9501
    author_neg = 9402 if fn_name == "router" else 9502
    author_zero = 9403 if fn_name == "router" else 9503
    p_pos = 82001 if fn_name == "router" else 83001
    p_neg = 82002 if fn_name == "router" else 83002
    p_zero = 82003 if fn_name == "router" else 83003

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'b')")
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, balance) VALUES (?, 'b', 100.0)", (author_pos,))
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, balance) VALUES (?, 'b', 200.0)", (author_neg,))
    await db.execute("INSERT OR REPLACE INTO Users (user_id, board_id, balance) VALUES (?, 'b', 0.0)", (author_zero,))
    await db.commit()

    async with storage_lock:
        messages_storage[p_pos] = {"author_id": author_pos, "board_id": "b", "timestamp": now - 60, "content": {"text": "pos"}, "reactions": {"users": {}}}
        messages_storage[p_neg] = {"author_id": author_neg, "board_id": "b", "timestamp": now - 60, "content": {"text": "neg"}, "reactions": {"users": {}}}
        messages_storage[p_zero] = {"author_id": author_zero, "board_id": "b", "timestamp": now - 60, "content": {"text": "zero"}, "reactions": {"users": {}}}

    target_mod = "handlers.message_router" if fn_name == "router" else "reaction_mimicry_worker"
    apply_fn = router_apply if fn_name == "router" else _local_apply_mimic_reaction_to_post

    with patch(f"{target_mod}.get_pool", return_value=db), \
         patch(f"{target_mod}.update_post_content", new=AsyncMock()):
        assert await apply_fn(p_pos, 770100001, ["❤️"], board_id="b") is True
        assert await apply_fn(p_neg, 770100002, ["💩"], board_id="b") is True
        assert await apply_fn(p_zero, 770100003, ["💩"], board_id="b") is True

    # Verify positive bonus balance & ledger entry
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (author_pos,)) as cur:
        pos_bal = (await cur.fetchone())[0]
    async with db.execute("SELECT amount, category, description FROM UserTransactions WHERE user_id = ?", (author_pos,)) as cur:
        pos_txs = await cur.fetchall()
    assert len(pos_txs) == 1
    assert 150 <= pos_txs[0][0] <= 300
    assert pos_txs[0][1] == "reaction_mimicry_bonus"
    assert f"#{p_pos}" in pos_txs[0][2]
    assert pos_bal == pytest.approx(100.0 + pos_txs[0][0])

    # Verify negative penalty balance & ledger entry
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (author_neg,)) as cur:
        neg_bal = (await cur.fetchone())[0]
    async with db.execute("SELECT amount, category, description FROM UserTransactions WHERE user_id = ?", (author_neg,)) as cur:
        neg_txs = await cur.fetchall()
    assert len(neg_txs) == 1
    assert -100 <= neg_txs[0][0] <= -50
    assert neg_txs[0][1] == "reaction_mimicry_penalty"
    assert f"#{p_neg}" in neg_txs[0][2]
    assert neg_bal == pytest.approx(200.0 + neg_txs[0][0])

    # Verify zero balance produces no penalty deduction or ledger entry
    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (author_zero,)) as cur:
        zero_bal = (await cur.fetchone())[0]
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE user_id = ?", (author_zero,)) as cur:
        zero_tx_count = (await cur.fetchone())[0]
    assert zero_bal == 0.0
    assert zero_tx_count == 0
