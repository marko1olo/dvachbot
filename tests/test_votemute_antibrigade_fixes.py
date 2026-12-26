# -*- coding: utf-8 -*-
"""Regression tests for votemute anti-brigade without pardoned strike bans or 7d account-age gate."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

import votemute_engine as ve


async def _seed_user_and_posts(db, user_id: int, board_id: str, created_at: float, post_timestamps: list[float]) -> None:
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, board_id))
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, status, created_at) VALUES (?, ?, 'active', ?)",
        (user_id, board_id, created_at),
    )
    for ts in post_timestamps:
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, '{}', ?, 0)",
            (board_id, user_id, ts),
        )
    await db.commit()


@pytest.mark.asyncio
async def test_fresh_account_with_5_posts_is_eligible(isolated_test_db):
    db = isolated_test_db
    ve.active_votemutes.clear()
    now = time.time()
    fresh_uid = 810001
    target_uid = 820001

    # Brand new user created 5 minutes ago with 5 recent posts today
    await _seed_user_and_posts(
        db, fresh_uid, "b", created_at=now - 300,
        post_timestamps=[now - 240, now - 180, now - 120, now - 60, now - 10],
    )
    await _seed_user_and_posts(db, target_uid, "b", created_at=now - 86400, post_timestamps=[now - 30])

    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._is_admin_safe", return_value=False):
        ok, reason = await ve.check_voter_eligibility(fresh_uid, "b", db=db)
        assert ok is True, f"Fresh active voter should be eligible: {reason}"

        vote_ok, vote_msg, yes_cnt, _ = await ve.start_or_add_vote(
            board_id="b", target_id=target_uid, post_num=770001, voter_id=fresh_uid
        )
        assert vote_ok is True, f"Vote failed: {vote_msg}"
        assert yes_cnt == 1


@pytest.mark.asyncio
async def test_pardoned_votes_do_not_ban_voter(isolated_test_db):
    db = isolated_test_db
    ve.active_votemutes.clear()
    now = time.time()
    voter_uid = 810002
    new_target = 820002

    await _seed_user_and_posts(
        db, voter_uid, "b", created_at=now - 3600,
        post_timestamps=[now - 500, now - 400, now - 300, now - 200, now - 100],
    )
    await _seed_user_and_posts(db, new_target, "b", created_at=now - 3600, post_timestamps=[now - 20])

    # Seed 4 pardoned votemutes over the past week where voter_uid voted 'yes'
    await ve.ensure_votemute_tables(db)
    for idx in range(4):
        vid = f"vm_old_pardon_{idx}"
        tid = 830000 + idx
        await db.execute(
            """INSERT INTO Votemutes
               (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status, yes_votes)
               VALUES (?, 'b', ?, ?, ?, ?, ?, 'pardoned', 5)""",
            (vid, tid, 700100 + idx, voter_uid, now - (86400 * (idx + 1)), now - (86400 * (idx + 1)) + 600),
        )
        await db.execute(
            "INSERT INTO VotemuteVotes (vote_id, voter_id, vote_type, voted_at) VALUES (?, ?, 'yes', ?)",
            (vid, voter_uid, now - (86400 * (idx + 1))),
        )
    await db.commit()

    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._is_admin_safe", return_value=False):
        ok, reason = await ve.check_voter_eligibility(voter_uid, "b", db=db)
        assert ok is True, f"Pardoned votes must never ban voters: {reason}"

        vote_ok, vote_msg, yes_cnt, _ = await ve.start_or_add_vote(
            board_id="b", target_id=new_target, post_num=770002, voter_id=voter_uid
        )
        assert vote_ok is True, f"Vote blocked after pardoned sessions: {vote_msg}"
        assert yes_cnt == 1


@pytest.mark.asyncio
async def test_lift_unbribable_folk_mute_only_pardons_active_or_recent(isolated_test_db):
    db = isolated_test_db
    ve.active_votemutes.clear()
    now = time.time()
    target_uid = 820003

    await ve.ensure_votemute_tables(db)
    # 1 old executed session (2 hours ago) and 1 current active session
    await db.execute(
        """INSERT INTO Votemutes
           (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status)
           VALUES ('vm_old_exec', 'b', ?, 710001, 111, ?, ?, 'executed')""",
        (target_uid, now - 7200, now - 6600),
    )
    await db.execute(
        """INSERT INTO Votemutes
           (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status)
           VALUES ('vm_curr_active', 'b', ?, 710002, 222, ?, ?, 'active')""",
        (target_uid, now - 60, now + 540),
    )
    await db.commit()

    lifted = await ve.lift_unbribable_folk_mute(target_uid, "b", db=db)
    assert lifted is True

    async with db.execute("SELECT vote_id, status FROM Votemutes WHERE target_id = ?", (target_uid,)) as cur:
        statuses = dict(await cur.fetchall())

    assert statuses["vm_old_exec"] == "executed"
    assert statuses["vm_curr_active"] == "pardoned"


@pytest.mark.asyncio
async def test_antibrigade_immunity_cooldown_retaliation_and_referral_cluster_remain(isolated_test_db):
    db = isolated_test_db
    ve.active_votemutes.clear()
    now = time.time()

    await ve.ensure_votemute_tables(db)
    await db.execute(
        "CREATE TABLE IF NOT EXISTS Referrals (referrer_id INTEGER NOT NULL, referred_id INTEGER NOT NULL, created_at REAL)"
    )

    initiator = 810010
    peer_ref = 810011
    unrelated = 810012
    target = 820010
    immune_target = 820011

    for uid in (initiator, peer_ref, unrelated):
        await _seed_user_and_posts(
            db, uid, "b", created_at=now - 1000,
            post_timestamps=[now - 900, now - 800, now - 700, now - 600, now - 500],
        )
    await _seed_user_and_posts(db, target, "b", created_at=now - 1000, post_timestamps=[now - 10])
    await _seed_user_and_posts(db, immune_target, "b", created_at=now - 1000, post_timestamps=[now - 10])

    # Referral link between initiator and peer_ref
    await db.execute("INSERT INTO Referrals (referrer_id, referred_id, created_at) VALUES (?, ?, ?)", (initiator, peer_ref, now - 500))
    # Target immunity set for immune_target
    await db.execute(
        "INSERT INTO UserImmunity (user_id, immunity_type, expires_at) VALUES (?, ?, ?)",
        (immune_target, ve.IMMUNITY_TYPE_VOTEMUTE, now + 3600),
    )
    await db.commit()

    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._is_admin_safe", return_value=False):
        # 1. Target immunity still blocks votemute
        ok_imm, msg_imm, _, _ = await ve.start_or_add_vote("b", immune_target, 780001, unrelated)
        assert ok_imm is False
        assert "иммунитет" in msg_imm.lower()

        # 2. Start votemute on normal target
        ok_start, _, _, _ = await ve.start_or_add_vote("b", target, 780002, initiator)
        assert ok_start is True

        # 3. Referral cluster peer cannot also vote YES in same session
        ok_ref, msg_ref, _, _ = await ve.start_or_add_vote("b", target, 780002, peer_ref, vote_type="yes")
        assert ok_ref is False
        assert "кластер" in msg_ref.lower()

        # 4. Target cannot retaliate against initiator while votemute against target is open
        await _seed_user_and_posts(
            db, target, "b", created_at=now - 1000,
            post_timestamps=[now - 400, now - 300, now - 200, now - 100],
        )
        ok_ret, msg_ret, _, _ = await ve.start_or_add_vote("b", initiator, 780003, target)
        assert ok_ret is False
        assert "открыт вотум" in msg_ret.lower() or "ответный" in msg_ret.lower()
