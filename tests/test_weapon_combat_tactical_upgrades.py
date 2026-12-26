# -*- coding: utf-8 -*-
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.database
import combat_moderation_engine
import criminal_syndicate_engine as cse
import dice_duel_engine as dde
import heist_and_loan_engine as hle
import main
import russian_roulette_pvp as rr
import shared_state
import wardrobe_engine
from common.bot_helpers import check_attacker_combat_debuffs, _get_user_active_items
from whale_economy_engine import execute_oligarch_raid


@pytest.fixture(autouse=True)
def _clean_states_for_tactical_tests(isolated_test_db):
    shared_state.reset_combat_state()
    combat_moderation_engine.reset_combat_moderation_state()
    dde.active_dice_games.clear()
    dde.user_active_dice_game.clear()
    dde.pair_last_dice_duel.clear()
    rr.active_rr_games.clear()
    rr.user_active_rr_game.clear()
    with patch("main.get_pool", AsyncMock(return_value=isolated_test_db)), \
         patch("dice_duel_engine.get_pool", AsyncMock(return_value=isolated_test_db)), \
         patch("russian_roulette_pvp.get_pool", AsyncMock(return_value=isolated_test_db)):
        yield
    shared_state.reset_combat_state()
    combat_moderation_engine.reset_combat_moderation_state()
    dde.active_dice_games.clear()
    dde.user_active_dice_game.clear()
    dde.pair_last_dice_duel.clear()
    rr.active_rr_games.clear()
    rr.user_active_rr_game.clear()


def _mk_reply_msg(user_id: int, target_id: int):
    msg = MagicMock()
    msg.from_user = MagicMock()
    msg.from_user.id = user_id
    msg.from_user.first_name = f"U{user_id}"
    msg.from_user.full_name = f"User {user_id}"
    msg.chat = MagicMock()
    msg.chat.id = 99991
    msg.message_id = 5001
    msg.reply_to_message = MagicMock()
    msg.reply_to_message.message_id = 5000
    msg.reply_to_message.chat = msg.chat
    msg.reply_to_message.from_user = MagicMock()
    msg.reply_to_message.from_user.id = target_id
    msg.answer = AsyncMock()
    msg.reply = AsyncMock()
    msg.delete = AsyncMock()
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock(return_value=MagicMock(message_id=5002))
    return msg


def test_toxicity_pierces_mute_reduction_and_extends_duration():
    now = int(time.time())
    helmet_items = {"equipped_head": "hat_helmet", "hat_helmet_expires": now + 3600}

    with patch("random.random", return_value=0.99):
        # Baseline (toxicity=0): 900 * 0.50 = 450s
        dur_base, _, _ = combat_moderation_engine.calculate_combat_duration_and_backfire(
            101, 201, "shoot", target_posts=300, target_items=helmet_items
        )
        assert dur_base == 450

        # High toxicity (100): +30% dur -> 1170s, pierces -25% from helmet (50% -> 25%) -> 878s
        dur_tox, _, _ = combat_moderation_engine.calculate_combat_duration_and_backfire(
            101, 201, "shoot", target_posts=300, target_items=helmet_items, attacker_toxicity=100
        )
        assert dur_tox > dur_base
        assert dur_tox == 878


def test_cyber_ushanka_grants_laxative_immunity():
    now = int(time.time())
    items = {"equipped_head": "hat_cyber_ushanka", "hat_cyber_ushanka_is_permanent": True}
    stats = wardrobe_engine.get_wardrobe_total_stats(items, current_time=now)
    assert stats["laxative_immunity"] is True


@pytest.mark.asyncio
async def test_disarm_and_foam_block_attacks_and_preserve_300s_cd(isolated_test_db):
    now = int(time.time())
    msg = _mk_reply_msg(1111, 2222)
    blocked = await check_attacker_combat_debuffs(msg, {"disarmed_until": now + 200}, now=now)
    assert blocked is True
    msg.answer.assert_called_once()
    assert "ОБЕЗОРУЖЕН ПЕНОЙ" in msg.answer.call_args[0][0]

    # Escalating cooldown must not truncate 300s base_seconds down to 180s
    for _ in range(4):
        cd = shared_state.calculate_escalating_combat_cooldown(3333, 300)
        assert cd >= 300


@pytest.mark.asyncio
async def test_shoot_and_partyvan_save_weapons_on_15_to_49_posts(isolated_test_db):
    db = isolated_test_db
    attacker = 80101
    target = 80102
    await common.database.add_user_global_balance(db, attacker, "b", 5000.0)
    await db.execute(
        "UPDATE Users SET posts_count = 300, active_items = ? WHERE user_id = ? AND board_id = 'b'",
        (json.dumps({"mute_gun": True, "partyvan_gun": True}), attacker),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 100.0, 25, '{}')",
        (target,),
    )
    await db.commit()

    msg = _mk_reply_msg(attacker, target)
    with patch("main.get_author_id_by_reply", AsyncMock(return_value=target)):
        await main.cmd_shoot(msg, board_id="b")
        await main.cmd_partyvan(msg, board_id="b")

    assert target not in main.board_data.get("b", {}).get("mutes", {})
    items = await _get_user_active_items(db, attacker, "b")
    assert items.get("mute_gun") is True
    assert items.get("partyvan_gun") is True


@pytest.mark.asyncio
async def test_pepperspray_cracks_shield_and_ignores_broken_helmet(isolated_test_db):
    db = isolated_test_db
    attacker = 80201
    target_shield = 80202
    target_broken = 80203
    now = int(time.time())

    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 1000.0, 200, ?)",
        (attacker, json.dumps({"pepperspray_gun": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 1000.0, 200, ?)",
        (target_shield, json.dumps({"reflect_shield_until": now + 3600, "shield_until": now + 3600})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 1000.0, 200, ?)",
        (target_broken, json.dumps({"equipped_head": "hat_helmet", "hat_helmet_expires": now + 3600, "hat_helmet_broken": True, "hat_helmet_durability": 0.0})),
    )
    await db.commit()

    msg1 = _mk_reply_msg(attacker, target_shield)
    with patch("main.get_author_id_by_reply", AsyncMock(return_value=target_shield)):
        await main.cmd_pepperspray(msg1, board_id="b")

    ts_items = await _get_user_active_items(db, target_shield, "b")
    rem_after = ts_items.get("reflect_shield_until", 0) - now
    assert 1700 <= rem_after <= 1850
    atk_items = await _get_user_active_items(db, attacker, "b")
    assert atk_items.get("peppersprayed_until", 0) == 0  # Attacker NOT self-blinded

    # Give spray again and verify broken helmet does NOT block
    shared_state.reset_combat_state()
    combat_moderation_engine.reset_combat_moderation_state()
    await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ?", (json.dumps({"pepperspray_gun": True}), attacker))
    await db.commit()

    msg2 = _mk_reply_msg(attacker, target_broken)
    with patch("main.get_author_id_by_reply", AsyncMock(return_value=target_broken)):
        await main.cmd_pepperspray(msg2, board_id="b")

    tb_items = await _get_user_active_items(db, target_broken, "b")
    assert tb_items.get("peppersprayed_until", 0) > now


@pytest.mark.asyncio
async def test_rob_foam_reveal_and_blind_heist_combo(isolated_test_db):
    db = isolated_test_db
    robber = 80301
    victim = 80302
    now = int(time.time())

    await common.database.add_user_global_balance(db, robber, "b", 1000.0)
    await common.database.add_user_global_balance(db, victim, "b", 50000.0)
    await db.execute(
        "UPDATE Users SET posts_count = 200, active_items = ? WHERE user_id = ?",
        (json.dumps({"knife_gun": True, "equipped_torso": "body_straitjacket", "body_straitjacket_is_permanent": True}), robber),
    )
    # Victim has stealth_profile + fake_ksiva, BUT is revealed by OBЭП foam & blinded by pepper
    v_items = {
        "equipped_face": "face_anon_mask",
        "face_anon_mask_is_permanent": True,
        "fake_ksiva": 1,
        "peppersprayed_until": now + 600,
        "foamed_reveal_until": now + 200,
    }
    await db.execute("UPDATE Users SET posts_count = 200, active_items = ? WHERE user_id = ?", (json.dumps(v_items), victim))
    await db.commit()

    msg = _mk_reply_msg(robber, victim)
    with patch("main.get_author_id_by_reply", AsyncMock(return_value=victim)), \
         patch("random.random", return_value=0.0):  # would normally trigger 65% fake_ksiva + deflect if not disabled/pierced!
        await main.cmd_rob(msg, board_id="b")

    assert msg.answer.called or msg.answer_photo.called
    v_bal_after = await common.database.get_user_global_balance(db, victim)
    assert v_bal_after < 50000.0  # Rob succeeded through foam-revealed stealth & blind target!


@pytest.mark.asyncio
async def test_arrest_seizes_dirty_cash_and_expired_passport_fails(isolated_test_db):
    db = isolated_test_db
    officer = 80401
    criminal = 80402
    voters = [80411, 80412, 80413, 80414, 80415]
    now = int(time.time())

    for vid in voters:
        await common.database.add_user_global_balance(db, vid, "b", 1000.0)
        await db.execute("UPDATE Users SET posts_count = 50 WHERE user_id = ?", (vid,))

    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 0.0, 100, ?)",
        (officer, json.dumps({"ksiva_polkovnik": 1})),
    )
    await common.database.add_user_global_balance(db, criminal, "b", 500000.0)
    await db.execute(
        "UPDATE Users SET active_items = ? WHERE user_id = ?",
        (json.dumps({
            "wanted_stars": 2,
            "bounty_pool": 10000.0,
            "dirty_balance": 100000.0,
            "diplomatic_passport": True,
            "diplomatic_passport_until": now - 10,  # Expired 10s ago!
        }), criminal),
    )
    await db.commit()

    # 1. Expired diplomatic passport must NOT block oligarch raid
    raid_res = await execute_oligarch_raid(db, voter_ids=voters, target_id=criminal)
    assert raid_res["ok"] is True

    # 2. Arrest must seize 50% of dirty_balance + pay capture bonus
    ok, msg, meta = await cse.execute_arrest(db, officer, criminal, "b")
    assert ok is True
    assert meta["seized_dirty"] == 50000.0
    assert meta["dirty_bonus"] == 7500.0
    c_after = await cse.load_user_active_items(db, criminal, "b")
    assert c_after["dirty_balance"] == 50000.0


def test_heist_gear_ignores_broken_and_expired():
    now = int(time.time())
    assert hle.count_user_combat_gear({"equipped_weapon": "shit_gun"}) == 1
    assert hle.count_user_combat_gear({"equipped_head": "hat_helmet", "hat_helmet_broken": True}) == 0
    assert hle.count_user_combat_gear({"equipped_head": "hat_helmet", "hat_helmet_expires": now - 5}) == 0


@pytest.mark.asyncio
async def test_rr_drum_spin_and_dice_six_jackpot(isolated_test_db):
    db = isolated_test_db
    p1, p2 = 80501, 80502
    await common.database.add_user_global_balance(db, p1, "b", 10000.0)
    await common.database.add_user_global_balance(db, p2, "b", 10000.0)

    ok, _, gid = await rr.create_rr_challenge("b", p1, 500)
    assert ok
    ok_acc, _, _ = await rr.accept_rr_challenge(gid, p2)
    assert ok_acc

    async with rr.rr_lock:
        g = rr.active_rr_games[gid]
        g["current_chamber"] = 4
        turn_uid = g["turn"]

    ok_sp, msg_sp, g_sp = await rr.spin_rr_drum(gid, turn_uid)
    assert ok_sp is True
    assert g_sp["current_chamber"] == 0
    ok_sp2, _, _ = await rr.spin_rr_drum(gid, turn_uid)
    assert ok_sp2 is False  # Only 1 spin per match

    # Dice combo tiebreak + 6+6 0% rake jackpot (fresh players not locked in active RR)
    p3, p4 = 80503, 80504
    await common.database.add_user_global_balance(db, p3, "b", 10000.0)
    await common.database.add_user_global_balance(db, p4, "b", 10000.0)
    ok_d, _, d_gid = await dde.create_dice_challenge("b", p3, 1000)
    assert ok_d
    ok_da, _, _ = await dde.accept_dice_challenge(d_gid, p4)
    assert ok_da
    async with dde.dice_engine_lock:
        dg = dde.active_dice_games[d_gid]
        dg["p1_rolls"][1] = [6, 6]
        dg["p2_rolls"][1] = [5, 5]
        dg["current_turn"] = p4
        dg["state"] = "resolving"
    p3_before = await common.database.get_user_global_balance(db, p3)
    ok_fin, _, dg_fin = await dde._evaluate_and_finish_round(d_gid, 1, None)
    assert ok_fin is True
    assert dg_fin["winner"] == p3
    assert dg_fin["rake"] == 0
    p3_after = await common.database.get_user_global_balance(db, p3)
    assert p3_after == p3_before + 2000  # 100% pot on 6+6!


@pytest.mark.asyncio
async def test_classic_duel_photo_lobby_bet_k_suffix_and_watchdog_accept_button(isolated_test_db):
    db = isolated_test_db
    challenger = 80601
    target = 80602
    await common.database.add_user_global_balance(db, challenger, "b", 5000.0)
    await db.execute("UPDATE Users SET posts_count = 100 WHERE user_id = ?", (challenger,))
    await db.commit()

    # 1. cb_duel_lobby_bet must work even when /casino banner message is a photo (no text, only caption)
    cb = MagicMock()
    cb.from_user = MagicMock(id=challenger)
    cb.data = "duel_lobby_bet:1000"
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    photo_msg = MagicMock()
    photo_msg.chat = MagicMock(id=challenger)
    photo_msg.message_id = 777
    photo_msg.photo = [MagicMock()]
    photo_msg.text = None
    photo_msg.caption = "Casino Banner"
    photo_msg.edit_caption = AsyncMock()
    photo_msg.edit_text = AsyncMock()
    cb.message = photo_msg

    await main.cb_duel_lobby_bet(cb, "b")
    assert photo_msg.edit_caption.called or photo_msg.edit_text.called
    edit_call = photo_msg.edit_caption if photo_msg.edit_caption.called else photo_msg.edit_text
    kb = edit_call.call_args.kwargs.get("reply_markup")
    assert kb is not None
    cb_datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "duel_create_fast:1000" in cb_datas

    # 2. _handle_duel_create parses human '1k' bet and classic_duel_watchdog_step preserves Accept button
    main._active_duels.pop(challenger, None)
    main._duel_cooldowns.pop(challenger, None)
    create_msg = MagicMock()
    create_msg.from_user = MagicMock(id=challenger)
    create_msg.chat = MagicMock(id=99992)
    create_msg.reply_to_message = None
    create_msg.answer = AsyncMock(return_value=MagicMock(message_id=6101, chat=MagicMock(id=99992)))
    create_msg.bot = MagicMock()
    create_msg.bot.edit_message_caption = AsyncMock()
    create_msg.bot.edit_message_text = AsyncMock()

    def _close_spawned_coro(coro, *args, **kwargs):
        if hasattr(coro, "close"):
            coro.close()
        return MagicMock()

    with patch("main.spawn_task", side_effect=_close_spawned_coro):
        await main._handle_duel_create(create_msg, "b", ["1k"])

    assert challenger in main._active_duels
    assert main._active_duels[challenger]["amount"] == 1000
    # Force 15s tick and target_id check
    main._active_duels[challenger]["last_tick_ts"] = time.time() - 20.0
    main._active_duels[challenger]["target_id"] = target
    await main.classic_duel_watchdog_step(bot=create_msg.bot)

    assert create_msg.bot.edit_message_text.called
    tick_kwargs = create_msg.bot.edit_message_text.call_args.kwargs
    tick_kb = tick_kwargs.get("reply_markup")
    tick_cbs = [btn.callback_data for row in tick_kb.inline_keyboard for btn in row]
    assert any(d.startswith("duel_accept:") for d in tick_cbs)
    assert any(d.startswith("duel_cancel:") for d in tick_cbs)
    main._active_duels.pop(challenger, None)


@pytest.mark.asyncio
async def test_newbie_under_50_posts_never_triggers_backfire(isolated_test_db):
    db = isolated_test_db
    attacker = 80911
    victim = 80912
    for _ in range(5):
        combat_moderation_engine.record_combat_attack(attacker, victim, "shoot")
        combat_moderation_engine.record_combat_attack(attacker, victim, "partyvan")
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000.0, 200, ?)",
        (attacker, json.dumps({"mute_gun": True, "partyvan_gun": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 500.0, 20, '{}')",
        (victim,),
    )
    await db.commit()

    msg = _mk_reply_msg(attacker, victim)
    with patch("main.get_author_id_by_reply", AsyncMock(return_value=victim)), \
         patch("random.random", return_value=0.0):
        await main.cmd_shoot(msg, board_id="b")
        await main.cmd_partyvan(msg, board_id="b")

    assert attacker not in main.board_data.get("b", {}).get("mutes", {})
    items = await _get_user_active_items(db, attacker, "b")
    assert items.get("mute_gun") is True
    assert items.get("partyvan_gun") is True


@pytest.mark.asyncio
async def test_rob_broke_victim_does_not_lock_cooldown_and_extinguish_clears_foam_reveal(isolated_test_db):
    db = isolated_test_db
    attacker = 80701
    victim = 80702
    now = int(time.time())

    # 1. Victim with 0 balance must NOT receive 30s rob lock
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 500.0, 100, ?)",
        (attacker, json.dumps({"knife_gun": True})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 0.0, 100, '{}')",
        (victim,),
    )
    await db.commit()

    rob_msg = _mk_reply_msg(attacker, victim)
    with patch("main.get_author_id_by_reply", AsyncMock(return_value=victim)):
        await main.cmd_rob(rob_msg, board_id="b")
    assert shared_state.get_victim_rob_cooldown_remaining(victim) == 0

    # 2. Self /extinguish wash clears foamed_reveal_until alongside foamed_until & disarmed_until
    await db.execute(
        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
        (json.dumps({
            "extinguisher_obep": True,
            "extinguisher_obep_charges": 2,
            "foamed_until": now + 200,
            "disarmed_until": now + 200,
            "foamed_reveal_until": now + 200,
            "equipped_face": "face_anon_mask",
            "face_anon_mask_is_permanent": True,
        }), victim),
    )
    await db.commit()
    ext_msg = MagicMock()
    ext_msg.from_user = MagicMock(id=victim)
    ext_msg.reply_to_message = None
    ext_msg.reply = AsyncMock()
    ext_msg.answer = AsyncMock()
    await main.cmd_extinguish(ext_msg, board_id="b")

    v_after = await _get_user_active_items(db, victim, "b")
    assert not v_after.get("foamed_until")
    assert not v_after.get("disarmed_until")
    assert not v_after.get("foamed_reveal_until")


@pytest.mark.asyncio
async def test_criminal_attacks_blocked_by_foam_and_auction_empty_cmd_ok(isolated_test_db):
    db = isolated_test_db
    thief = 80801
    victim = 80802
    now = int(time.time())
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000.0, 200, ?)",
        (thief, json.dumps({"lockpicks": 2, "foamed_until": now + 200, "disarmed_until": now + 200})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000.0, 200, '{}')",
        (victim,),
    )
    await db.commit()

    p_msg = _mk_reply_msg(thief, victim)
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await cse.cmd_pickpocket(p_msg, board_id="b")
    assert p_msg.answer.called
    assert "ОБЕЗОРУЖЕН ПЕНОЙ" in p_msg.answer.call_args[0][0]

    # Empty /auction must not crash with UnboundLocalError
    import auction_engine
    auc_msg = MagicMock()
    auc_msg.from_user = MagicMock(id=thief)
    auc_msg.text = "/auction"
    auc_msg.board_id = "b"
    auc_msg.reply = AsyncMock()
    with patch("auction_engine.get_pool", AsyncMock(return_value=db)):
        await auction_engine.cmd_auction(auc_msg, board_id="b")
    assert auc_msg.reply.called
    assert "АУКЦИОННЫЙ ДОМ" in auc_msg.reply.call_args[0][0]


@pytest.mark.asyncio
async def test_cmd_use_pills_no_free_cure_cmd_cure_chloroform_extinguish_sync_and_duel_guards(isolated_test_db):
    """Verify anti-exploit /use pills check, /cure chloroformed_until, cross-board sync, and duel guards."""
    db = isolated_test_db
    attacker = 81801
    victim = 81802
    stranger = 81803
    now = int(time.time())

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('po', 'Politota'), ('vg', 'Video Games')")
    # 1. /use аптечка without pills_gun or pills_count must be rejected without clearing debuffs
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 500.0, 100, ?)",
        (victim, json.dumps({"chloroformed_until": now + 300, "cursed_until": now + 300})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'po', 500.0, 100, ?)",
        (victim, json.dumps({"chloroformed_until": now + 300})),
    )
    await db.commit()

    use_msg = MagicMock()
    use_msg.from_user = MagicMock(id=victim)
    use_msg.text = "/use аптечка"
    use_msg.reply = AsyncMock()
    use_msg.answer = AsyncMock()
    await main.cmd_use(use_msg, board_id="b")
    assert "нет Аптечки" in use_msg.reply.call_args[0][0]
    v_b = await _get_user_active_items(db, victim, "b")
    assert v_b.get("chloroformed_until", 0) > now

    # With pills_count=2, /use decrements to 1 and clears chloroformed_until & cursed_until across boards
    v_b["pills_count"] = 2
    await db.execute("UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'", (json.dumps(v_b), victim))
    await db.commit()
    await main.cmd_use(use_msg, board_id="b")
    v_b_after = await _get_user_active_items(db, victim, "b")
    assert v_b_after.get("pills_count") == 1
    assert not v_b_after.get("chloroformed_until")
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'po'", (victim,)) as cur:
        po_raw = json.loads((await cur.fetchone())[0])
    assert not po_raw.get("chloroformed_until")

    # 2. /cure also clears chloroformed_until
    await db.execute(
        "UPDATE Users SET balance = 5000.0, active_items = ? WHERE user_id = ? AND board_id = 'b'",
        (json.dumps({"chloroformed_until": now + 300}), victim),
    )
    await db.commit()
    cure_msg = MagicMock()
    cure_msg.from_user = MagicMock(id=victim)
    cure_msg.reply = AsyncMock()
    cure_msg.answer = AsyncMock()
    with patch("main.log_global_event", new=AsyncMock()):
        await main.cmd_cure(cure_msg, board_id="b")
    assert not (await _get_user_active_items(db, victim, "b")).get("chloroformed_until")

    # 3. /extinguish cross-board sync for target disarm & attacker charges + is_target_neutralized check
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000.0, 100, ?)",
        (attacker, json.dumps({"extinguisher_obep": True, "extinguisher_obep_charges": 2})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'po', 5000.0, 100, ?)",
        (attacker, json.dumps({"extinguisher_obep": True, "extinguisher_obep_charges": 2})),
    )
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000.0, 100, '{}')",
        (victim,),
    )
    await db.commit()
    ext_atk_msg = _mk_reply_msg(attacker, victim)
    with patch("main.get_author_id_by_reply", AsyncMock(return_value=victim)), \
         patch("main.log_global_event", new=AsyncMock()):
        await main.cmd_extinguish(ext_atk_msg, board_id="b")
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'po'", (attacker,)) as cur:
        atk_po = json.loads((await cur.fetchone())[0])
    assert atk_po.get("extinguisher_obep_charges") == 1
    is_neut, neut_reason = await main.is_target_neutralized(victim, "vg", db=db)
    assert is_neut is True and ("пен" in neut_reason.lower() or "обезоружен" in neut_reason.lower())

    # 4. Open duel stranger cannot decline, lobby non-owner cannot mutate bet
    from common.bot_helpers import decline_duel_logic, record_menu_owner
    shared_state._active_duels[attacker] = {
        "board_id": "b",
        "amount": 100,
        "target_id": None,
        "ts": time.time(),
        "msg_id": 10,
        "chat_id": 99991,
        "broadcast_msgs": [],
        "escrowed": False,
    }
    stranger_msg = MagicMock()
    stranger_msg.from_user = MagicMock(id=stranger)
    stranger_msg.bot = None
    stranger_msg.answer = AsyncMock()
    assert await decline_duel_logic(stranger_msg, attacker) is False
    assert attacker in shared_state._active_duels

    owner_chat_id = -10099991
    owner_msg_id = 777123
    record_menu_owner(owner_chat_id, owner_msg_id, attacker)
    foreign_cb = MagicMock()
    foreign_cb.from_user = MagicMock(id=stranger)
    foreign_cb.data = "duel_lobby_bet:500"
    foreign_cb.message = MagicMock()
    foreign_cb.message.chat = MagicMock(id=owner_chat_id, type="supergroup")
    foreign_cb.message.message_id = owner_msg_id
    foreign_cb.answer = AsyncMock()
    await main.cb_duel_lobby_bet(foreign_cb, board_id="b")
    assert "чужое лобби" in foreign_cb.answer.call_args.args[0].lower()

    foreign_cb.data = "duel_create_fast:500"
    await main.cb_duel_create_fast(foreign_cb, board_id="b")
    assert "чужое лобби" in foreign_cb.answer.call_args.args[0].lower()
