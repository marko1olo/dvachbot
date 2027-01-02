# -*- coding: utf-8 -*-
"""
Wave 25 targeted simulation & regression tests for:
1. votemute_engine: 5-anon dynamic quorum transparency, anti-brigade +1 cap (no 5 -> 6 -> 8),
   restart persistence of base_required_votes/active_1h_snapshot/clique/burst/quorum_reason,
   legacy row hard cap, expired/rejected next steps with is_isolated masking, and cmd_votemute join feedback.
2. combat_moderation_engine: extinguisher_obep vs aminazin role helpers, /shit brawl feedback helper,
   safe_callback_answer on expired Telegram queries, and persisted UserImmunity on appeal/bail.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

import combat_moderation_engine as cme
import votemute_engine as ve
from common.anon_identity import get_anon_id


async def _seed_user_and_posts(
    db,
    uid: int,
    board_id: str = "b",
    *,
    post_count: int = 5,
    age_sec: float = 600.0,
    created_age_sec: float = 30 * 86400.0,
    balance: float = 2000.0,
    is_isolated: int = 0,
) -> None:
    now = time.time()
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, f"/{board_id}/"))
    await db.execute(
        """INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, status, created_at, is_isolated, active_items)
           VALUES (?, ?, ?, ?, 'active', ?, ?, '{}')""",
        (uid, board_id, balance, post_count, now - created_age_sec, is_isolated),
    )
    for i in range(post_count):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES (?, ?, '{}', ?, 0)",
            (board_id, uid, now - age_sec - i * 5.0),
        )
    await db.commit()


async def _seed_shared_yes_history(db, user_a: int, user_b: int, count: int = 3) -> None:
    now = time.time()
    await ve.ensure_votemute_tables(db)
    for idx in range(count):
        vid = f"vm_hist_{user_a}_{user_b}_{idx}"
        tid = 990000 + idx
        ts = now - 3600.0 * (idx + 2)
        await db.execute(
            """INSERT OR REPLACE INTO Votemutes
               (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status, yes_votes, required_votes)
               VALUES (?, 'b', ?, ?, ?, ?, ?, 'expired', 2, 3)""",
            (vid, tid, 500000 + idx, user_a, ts, ts + 600.0),
        )
        await db.execute(
            "INSERT OR REPLACE INTO VotemuteVotes (vote_id, voter_id, vote_type, voted_at) VALUES (?, ?, 'yes', ?)",
            (vid, user_a, ts),
        )
        await db.execute(
            "INSERT OR REPLACE INTO VotemuteVotes (vote_id, voter_id, vote_type, voted_at) VALUES (?, ?, 'yes', ?)",
            (vid, user_b, ts + 10.0),
        )
    # Seed older co-votes (outside 24h cap, inside 7d lookback) so shared_targets=5 without tripping VOTER_YES_MAX_24H=4
    for idx in range(count, 5):
        vid = f"vm_hist_{user_a}_{user_b}_{idx}"
        tid = 990000 + idx
        ts = now - 86400.0 * (idx - count + 2)
        await db.execute(
            """INSERT OR REPLACE INTO Votemutes
               (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status, yes_votes, required_votes)
               VALUES (?, 'b', ?, ?, ?, ?, ?, 'expired', 2, 3)""",
            (vid, tid, 500000 + idx, user_a, ts, ts + 600.0),
        )
        await db.execute(
            "INSERT OR REPLACE INTO VotemuteVotes (vote_id, voter_id, vote_type, voted_at) VALUES (?, ?, 'yes', ?)",
            (vid, user_a, ts),
        )
        await db.execute(
            "INSERT OR REPLACE INTO VotemuteVotes (vote_id, voter_id, vote_type, voted_at) VALUES (?, ?, 'yes', ?)",
            (vid, user_b, ts + 10.0),
        )
    await db.commit()


def _make_cb(uid: int, data: str, *, caption: str | None = None) -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid, is_bot=False, username="u", first_name="U")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.id = 999999
    cb.bot.edit_message_caption = AsyncMock()
    cb.bot.edit_message_text = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=uid)
    cb.message.message_id = 777
    cb.message.caption = caption
    cb.message.text = None if caption is not None else "card"
    cb.message.photo = None
    cb.message.edit_text = AsyncMock()
    cb.message.edit_caption = AsyncMock()
    cb.message.edit_reply_markup = AsyncMock()
    return cb


# ---------------------------------------------------------------------------
# 1. Real 5-anon votemute brawl: upfront breakdown, +1 cap across restart, execute at 6/6
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_five_anon_votemute_brawl_transparent_quorum_and_no_runaway_bump(isolated_test_db):
    db = isolated_test_db
    ve.active_votemutes.clear()
    await ve.ensure_votemute_tables(db)

    target_id = 700100
    post_num = 643406
    await _seed_user_and_posts(db, target_id, "b", post_count=20, age_sec=30.0)
    await db.execute(
        "INSERT OR REPLACE INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (?, 'b', ?, '{}', ?, 0)",
        (post_num, target_id, time.time() - 20.0),
    )

    # Seed 11 additional distinct authors active in the last 1h (total 12 active_1h -> base ceil(12*0.35)=5)
    voters = [700201, 700202, 700203, 700204, 700205, 700206]
    for i, vid in enumerate(voters):
        # Voters 3..5 are young accounts (<72h) so burst logic would fire if uncapped
        c_age = 3600.0 if i in (2, 3, 4) else 30 * 86400.0
        await _seed_user_and_posts(db, vid, "b", post_count=5, age_sec=600.0, created_age_sec=c_age)
    for extra in range(5):
        await _seed_user_and_posts(db, 700300 + extra, "b", post_count=1, age_sec=900.0)

    # Shared co-vote history between voter 1 (initiator) and voter 2 -> triggers clique +1 (5 -> 6)
    await _seed_shared_yes_history(db, voters[0], voters[1], count=2)
    await db.commit()

    mute_mock = AsyncMock()
    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._is_admin_safe", return_value=False), \
         patch("votemute_engine._apply_unbribable_iron_mute", mute_mock), \
         patch("votemute_engine.clean_expired_votemutes", lambda: None):
        # Vote 1: upfront card explains base=5 from online=12 authors
        r1 = await ve.start_or_add_vote("b", target_id, post_num, voters[0], vote_type="yes")
        assert (r1.ok, r1.current_yes_votes, r1.is_executed) == (True, 1, False), f"r1 failed: {r1.message}"
        assert r1.required_votes == 5
        vm_key = ve.generate_votemute_key(target_id, post_num)
        vm_snap = ve.active_votemutes[vm_key]
        card1 = ve.get_votemute_card_text(
            post_num, target_id, 1, vm_snap["created_ts"],
            required_votes=5,
            base_required_votes=vm_snap["base_required_votes"],
            active_1h_snapshot=vm_snap["active_1h_snapshot"],
            quorum_reason=vm_snap["quorum_reason"],
        )
        assert "база 5" in card1
        assert "12 авт." in card1

        # Vote 2 (clique peer): bumps 5 -> 6 with exact explanation & req_bumped=True
        r2 = await ve.start_or_add_vote("b", target_id, post_num, voters[1], vote_type="yes")
        assert (r2.ok, r2.current_yes_votes, r2.is_executed) == (True, 2, False)
        assert r2.required_votes == 6
        assert r2.req_bumped is True
        assert "5→6" in r2.message
        assert "совпадения" in r2.message

        # Simulate bot restart: wipe in-memory cache completely!
        ve.active_votemutes.clear()
        resolved = await ve.resolve_votemute_token(ve.get_votemute_callback_token(target_id, post_num))
        assert resolved == (target_id, post_num)
        assert ve.active_votemutes[vm_key]["base_required_votes"] == 5
        assert ve.active_votemutes[vm_key]["active_1h_snapshot"] == 12
        assert ve.active_votemutes[vm_key]["clique_bumped_count"] == 1

        # Votes 3, 4, 5 (young accounts inside 20s burst window): MUST NOT bump past 6!
        for idx, vid in enumerate(voters[2:5], start=3):
            res = await ve.start_or_add_vote("b", target_id, post_num, vid, vote_type="yes")
            assert res.ok is True, f"Voter {idx} failed: {res.message}"
            assert res.required_votes == 6, f"Runaway bump on voter {idx}: {res.required_votes}"
            assert res.req_bumped is False
            assert res.is_executed is False

        # Vote 6 completes 6/6 and executes iron mute
        r6 = await ve.start_or_add_vote("b", target_id, post_num, voters[5], vote_type="yes")
        assert (r6.ok, r6.current_yes_votes, r6.is_executed) == (True, 6, True)
        assert r6.required_votes == 6

    async with db.execute(
        "SELECT required_votes, base_required_votes, active_1h_snapshot, clique_bumped_count, burst_bumped, quorum_reason, status "
        "FROM Votemutes WHERE vote_id = ?",
        (vm_key,),
    ) as cur:
        db_row = await cur.fetchone()
    assert db_row[0] == 6
    assert db_row[1] == 5
    assert db_row[2] == 12
    assert db_row[3] == 1
    assert db_row[4] == 0
    assert "совпадения" in db_row[5]
    assert db_row[6] == "executed"


@pytest.mark.asyncio
async def test_burst_bump_persists_across_restart_and_legacy_row_capped(isolated_test_db):
    db = isolated_test_db
    ve.active_votemutes.clear()
    await ve.ensure_votemute_tables(db)

    target_id = 701100
    post_num = 643410
    await _seed_user_and_posts(db, target_id, "b", post_count=10, age_sec=30.0)
    young_voters = [701201, 701202, 701203, 701204]
    for vid in young_voters:
        await _seed_user_and_posts(db, vid, "b", post_count=5, age_sec=600.0, created_age_sec=1800.0)

    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._is_admin_safe", return_value=False), \
         patch("votemute_engine.clean_expired_votemutes", lambda: None):
        r1 = await ve.start_or_add_vote("b", target_id, post_num, young_voters[0], vote_type="yes")
        assert r1.required_votes == 3
        r2 = await ve.start_or_add_vote("b", target_id, post_num, young_voters[1], vote_type="yes")
        assert r2.required_votes == 3
        # 3rd young voter inside 20s triggers burst bump: 3 -> 4
        r3 = await ve.start_or_add_vote("b", target_id, post_num, young_voters[2], vote_type="yes")
        assert r3.required_votes == 4
        assert r3.req_bumped is True
        assert "залп" in r3.message

        # Wipe memory (restart) and cast 4th young vote inside 20s -> must NOT double-bump!
        ve.active_votemutes.clear()
        r4 = await ve.start_or_add_vote("b", target_id, post_num, young_voters[3], vote_type="yes")
        assert r4.required_votes == 4
        assert r4.req_bumped is False
        assert r4.is_executed is True

    # Legacy row already at hard cap (7) must never escalate to 8+
    legacy_tid, legacy_post = 701900, 643499
    await _seed_user_and_posts(db, legacy_tid, "b", post_count=10, age_sec=30.0)
    await _seed_user_and_posts(db, 701901, "b", post_count=5, age_sec=600.0, created_age_sec=1800.0)
    await _seed_user_and_posts(db, 701902, "b", post_count=5, age_sec=600.0, created_age_sec=1800.0)
    await _seed_shared_yes_history(db, 701901, 701902, count=2)
    now = time.time()
    legacy_vid = ve.generate_votemute_key(legacy_tid, legacy_post)
    await db.execute(
        """INSERT INTO Votemutes (vote_id, board_id, target_id, post_num, initiator_id, created_at, expires_at, status, yes_votes, no_votes, required_votes)
           VALUES (?, 'b', ?, ?, 701901, ?, ?, 'active', 1, 0, 7)""",
        (legacy_vid, legacy_tid, legacy_post, now - 5, now + 595),
    )
    await db.execute(
        "INSERT INTO VotemuteVotes (vote_id, voter_id, vote_type, voted_at) VALUES (?, 701901, 'yes', ?)",
        (legacy_vid, now - 5),
    )
    await db.commit()
    ve.active_votemutes.clear()
    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._is_admin_safe", return_value=False), \
         patch("votemute_engine.clean_expired_votemutes", lambda: None):
        rl = await ve.start_or_add_vote("b", legacy_tid, legacy_post, 701902, vote_type="yes")
        assert rl.ok is True, f"rl failed: {rl.message}"
        assert rl.required_votes == 7
        assert rl.req_bumped is False


@pytest.mark.asyncio
async def test_votemute_expired_and_rejected_next_steps_respect_isolation_and_join_alert(isolated_test_db):
    db = isolated_test_db
    ve.active_votemutes.clear()
    await ve.ensure_votemute_tables(db)
    now = time.time()

    pub_tid, iso_tid = 702100, 702200
    await _seed_user_and_posts(db, pub_tid, "b", is_isolated=0)
    await _seed_user_and_posts(db, iso_tid, "b", is_isolated=1)

    # Non-isolated expired card offers /court and /partyvan + transparent breakdown
    pub_exp = ve.get_votemute_card_text(
        643501, pub_tid, 4, now - 700, is_expired=True, required_votes=6,
        base_required_votes=5, active_1h_snapshot=12, quorum_reason="частые совпадения голосов ЗА",
        target_is_isolated=False,
    )
    assert "НАРОДНЫЙ ВОТУМ ОТКЛОНЕН — ВРЕМЯ ВЫШЛО!" in pub_exp
    assert "база 5" in pub_exp
    assert "/court 643501" in pub_exp
    assert "/partyvan" in pub_exp

    # Isolated expired & rejected cards omit PvP/court hints and never leak anon tag
    iso_exp = ve.get_votemute_card_text(
        643502, iso_tid, 2, now - 700, is_expired=True, required_votes=5,
        target_is_isolated=True,
    )
    assert get_anon_id(iso_tid) not in iso_exp
    assert "/partyvan" not in iso_exp
    assert "/court" not in iso_exp

    iso_rej = ve.get_votemute_card_text(
        643503, iso_tid, 1, now - 60, no_votes=5, is_rejected=True, required_votes=5,
        target_is_isolated=True,
    )
    assert get_anon_id(iso_tid) not in iso_rej
    assert "/court" not in iso_rej

    # Expired keyboard keeps single button contract
    kb = ve.get_votemute_keyboard(pub_tid, 643501, 4, is_expired=True, required_votes=6)
    assert len(kb.inline_keyboard) == 1 and len(kb.inline_keyboard[0]) == 1

    # callback_votemute_info gives /court hint for non-isolated expired, neutral for isolated
    for tid, pnum, is_iso, expect_court in ((pub_tid, 643501, False, True), (iso_tid, 643502, True, False)):
        key = ve.generate_votemute_key(tid, pnum)
        ve.active_votemutes[key] = {
            "key": key, "board_id": "b", "target_id": tid, "post_num": pnum,
            "created_ts": now - 700, "expires_at": now - 100,
            "expired": True, "status": "expired",
        }
        cb = _make_cb(702999, f"vm_info:{ve.get_votemute_callback_token(tid, pnum)}")
        with patch("votemute_engine.get_pool", return_value=db):
            await ve.callback_votemute_info(cb)
        alert_txt = cb.answer.call_args.args[0]
        assert (f"/court {pnum}" in alert_txt) is expect_court
        assert get_anon_id(tid) not in alert_txt

    # cmd_votemute joining active session surfaces bump reason instead of dropping it
    join_tid, join_post, join_init, join_peer = 702300, 643510, 702301, 702302
    await _seed_user_and_posts(db, join_tid, "b", post_count=10, age_sec=30.0)
    await _seed_user_and_posts(db, join_init, "b", post_count=5, age_sec=600.0)
    await _seed_user_and_posts(db, join_peer, "b", post_count=5, age_sec=600.0)
    await _seed_shared_yes_history(db, join_init, join_peer, count=2)
    ve.active_votemutes.clear()
    with patch("votemute_engine.get_pool", return_value=db), \
         patch("votemute_engine._is_admin_safe", return_value=False), \
         patch("votemute_engine.clean_expired_votemutes", lambda: None):
        r_init = await ve.start_or_add_vote("b", join_tid, join_post, join_init, vote_type="yes")
        assert r_init.ok is True, f"join init failed: {r_init.message}"
        msg = MagicMock()
        msg.from_user = SimpleNamespace(id=join_peer)
        msg.chat = SimpleNamespace(id=join_peer, type="private")
        msg.reply_to_message = None
        msg.text = f"/votemute {join_post}"
        msg.caption = None
        msg.bot = MagicMock(id=999999)
        msg.answer = AsyncMock()
        with patch("votemute_engine._resolve_target_from_message", return_value=(join_post, join_tid)), \
             patch("votemute_engine._check_public_and_shadow_mute", return_value=(False, False)), \
             patch("votemute_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
            await ve.cmd_votemute(msg, board_id="b")
    join_text = msg.answer.call_args.args[0]
    assert "3→4" in join_text
    assert "совпадения" in join_text


# ---------------------------------------------------------------------------
# 2. combat_moderation_engine: roles, /shit status helper, safe_callback_answer, persisted immunity
# ---------------------------------------------------------------------------

def test_cleanse_item_roles_and_shit_brawl_helpers():
    assert cme.CLEANSE_ITEM_ROLES["pills"]["ally_rescue"] is False
    assert cme.CLEANSE_ITEM_ROLES["pills"]["offensive_disarm"] is False
    assert cme.CLEANSE_ITEM_ROLES["pills"]["anti_obep_raid"] is False
    assert cme.CLEANSE_ITEM_ROLES["extinguisher_obep"]["ally_rescue"] is True
    assert cme.CLEANSE_ITEM_ROLES["extinguisher_obep"]["offensive_disarm"] is True
    assert cme.CLEANSE_ITEM_ROLES["extinguisher_obep"]["anti_obep_raid"] is True

    assert cme.classify_extinguisher_mode(100, None, False) == "self_cleanse"
    assert cme.classify_extinguisher_mode(100, 100, True) == "self_cleanse"
    assert cme.classify_extinguisher_mode(100, 200, True) == "ally_rescue"
    assert cme.classify_extinguisher_mode(100, 200, False) == "offensive_disarm"

    guide = cme.format_extinguisher_vs_aminazin_guide(pills_price=60, ext_price=1200, charges=3)
    assert "Аминазин" in guide and "60 ₪" in guide
    assert "Огнетушитель ОБЭП" in guide and "400 ₪/зар." in guide
    assert "союзника" in guide and "стелса" in guide and "рейда ОБЭП" in guide

    status_mid = cme.format_shit_brawl_status(stacks=3, duration_sec=5400, rem_charges=4)
    assert "Слоёв на цели: 3" in status_mid and "зарядов: 4" in status_mid
    status_cap = cme.format_shit_brawl_status(stacks=7, duration_sec=10800, rem_charges=0)
    assert "(кап)" in status_cap and "/shop" in status_cap


@pytest.mark.asyncio
async def test_combat_appeal_survives_expired_callback_and_persists_immunity(isolated_test_db):
    db = isolated_test_db
    cme.reset_combat_moderation_state()
    await ve.ensure_votemute_tables(db)

    attacker, target, v1, v2, v3 = 88010, 88020, 88031, 88032, 88033
    for uid in (attacker, target, v1, v2, v3):
        await _seed_user_and_posts(db, uid, "b", post_count=20, balance=5000.0)

    sid = cme.create_combat_appeal_session("b", attacker, target, "partyvan", 3600)
    with patch.object(cme, "get_pool", AsyncMock(return_value=db)), \
         patch("common.bot_helpers.remove_regular_mute", AsyncMock()), \
         patch("main.deduct_user_global_balance", AsyncMock(return_value=(True, 4500.0))):
        # Expired Telegram query on vote 1 must not raise
        cb_old = _make_cb(v1, f"cappeal:{sid}")
        cb_old.answer = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="query is too old"))
        await cme.callback_combat_appeal(cb_old)
        assert v1 in cme.active_combat_appeals[sid].voters

        await cme.callback_combat_appeal(_make_cb(v2, f"cappeal:{sid}"))
        await cme.callback_combat_appeal(_make_cb(v3, f"cappeal:{sid}"))

    async with db.execute(
        "SELECT expires_at FROM UserImmunity WHERE user_id = ? AND immunity_type = 'votemute'",
        (target,),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None and float(row[0]) > time.time() + 3000.0

    # Bail also persists UserImmunity
    target2 = 88021
    payer = 88040
    await _seed_user_and_posts(db, target2, "b", post_count=20, balance=1000.0)
    await _seed_user_and_posts(db, payer, "b", post_count=20, balance=5000.0)
    sid2 = cme.create_combat_appeal_session("b", attacker, target2, "shoot", 900)
    with patch.object(cme, "get_pool", AsyncMock(return_value=db)), \
         patch("common.bot_helpers.remove_regular_mute", AsyncMock()), \
         patch("main.deduct_user_global_balance", AsyncMock(return_value=(True, 4500.0))), \
         patch("main.get_current_item_price", return_value=450):
        await cme.callback_combat_bail(_make_cb(payer, f"cbail:{sid2}"))

    async with db.execute(
        "SELECT expires_at FROM UserImmunity WHERE user_id = ? AND immunity_type = 'votemute'",
        (target2,),
    ) as cur:
        row2 = await cur.fetchone()
    assert row2 is not None and float(row2[0]) > time.time() + 3000.0
