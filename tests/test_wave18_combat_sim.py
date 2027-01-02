# -*- coding: utf-8 -*-
"""Wave 18 Track 4 simulation & regression tests (strictly isolated_test_db)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import battle_engine
import bet_engine
import combat_moderation_engine as cme
import common.season_config as season_config
import court_engine
import heist_and_loan_engine as hle
import ny_event_engine
import wardrobe_engine
from common.anon_identity import get_anon_id
from common.database import get_user_global_balance

MSK = timezone(timedelta(hours=3))


def _make_cb(uid: int, data: str, *, chat_type: str = "private", chat_id: int | None = None) -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid, is_bot=False, username="u", first_name="U")
    cb.data = data
    cb.answer = AsyncMock()
    cb._answered = False
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900, chat=SimpleNamespace(id=uid, type="private")))
    cb.bot.edit_message_text = AsyncMock()
    cid = chat_id if chat_id is not None else uid
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=cid, type=chat_type)
    cb.message.message_id = 500
    cb.message.edit_text = AsyncMock()
    cb.message.edit_reply_markup = AsyncMock()
    cb.message.answer = AsyncMock()
    return cb


def _make_msg(uid: int, text: str = "", *, chat_type: str = "private", chat_id: int | None = None, reply_to=None) -> MagicMock:
    m = MagicMock()
    m.from_user = SimpleNamespace(id=uid, is_bot=False, username="u", first_name="U")
    m.chat = SimpleNamespace(id=chat_id if chat_id is not None else uid, type=chat_type)
    m.message_id = 700
    m.text = text
    m.caption = None
    m.voice = None
    m.video_note = None
    m.audio = None
    m.animation = None
    m.document = None
    m.photo = None
    m.sticker = None
    m.reply_to_message = reply_to
    m.reply = AsyncMock()
    m.answer = AsyncMock()
    m.delete = AsyncMock()
    m.bot = MagicMock()
    m.bot.id = 999999
    m.bot.send_message = AsyncMock()
    return m


async def _seed_user(db, uid: int, board_id: str = "b", balance: float = 0.0, posts_count: int = 5, is_isolated: int = 0, active_items: dict | None = None):
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, f"/{board_id}/"))
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, board_id) DO UPDATE SET balance = excluded.balance, "
        "posts_count = excluded.posts_count, is_isolated = excluded.is_isolated, active_items = excluded.active_items",
        (uid, board_id, balance, posts_count, is_isolated, json.dumps(active_items or {})),
    )
    await db.commit()


# =============================================================================
# 1. combat_moderation_engine: is_isolated masking on appeal & bail
# =============================================================================


@pytest.mark.asyncio
async def test_combat_appeal_and_bail_mask_isolated_anon_tags(isolated_test_db):
    db = isolated_test_db
    cme.reset_combat_moderation_state()
    attacker, target, v1, v2, v3, payer = 81001, 81002, 81003, 81004, 81005, 81006
    for uid, iso, bal in [
        (attacker, 1, 5000.0),
        (target, 1, 1000.0),
        (v1, 0, 1000.0),
        (v2, 0, 1000.0),
        (v3, 0, 1000.0),
        (payer, 1, 5000.0),
    ]:
        await _seed_user(db, uid, balance=bal, posts_count=20, is_isolated=iso)

    sid = cme.create_combat_appeal_session("b", attacker, target, "partyvan", 3600)
    with (
        patch.object(cme, "get_pool", AsyncMock(return_value=db)),
        patch("common.bot_helpers.remove_regular_mute", AsyncMock()),
        patch("shared_state.set_partyvan_victim_immunity", MagicMock()),
        patch("main.deduct_user_global_balance", AsyncMock(return_value=(True, 4500.0))),
    ):
        for vid in (v1, v2, v3):
            cb = _make_cb(vid, f"cappeal:{sid}")
            await cme.callback_combat_appeal(cb)
        edited = cb.message.edit_text.call_args.args[0]
        assert get_anon_id(attacker) not in edited
        assert get_anon_id(target) not in edited
        assert "<b>Анон</b>" in edited

    # Bail path masks isolated payer & target
    sid2 = cme.create_combat_appeal_session("b", attacker, target, "shoot", 900)
    cb_bail = _make_cb(payer, f"cbail:{sid2}")
    with (
        patch.object(cme, "get_pool", AsyncMock(return_value=db)),
        patch("common.bot_helpers.remove_regular_mute", AsyncMock()),
        patch("shared_state.set_partyvan_victim_immunity", MagicMock()),
        patch("main.deduct_user_global_balance", AsyncMock(return_value=(True, 4500.0))),
        patch("main.get_current_item_price", return_value=450),
    ):
        await cme.callback_combat_bail(cb_bail)
    bail_text = cb_bail.message.edit_text.call_args.args[0]
    assert get_anon_id(payer) not in bail_text
    assert get_anon_id(target) not in bail_text


# =============================================================================
# 2. heist_and_loan_engine: dirty_balance MAX across boards + isolated labels
# =============================================================================


@pytest.mark.asyncio
async def test_loan_dirty_balance_takes_max_across_synced_boards(isolated_test_db):
    db = isolated_test_db
    uid = 82001
    # 300 dirty mirrored across 3 boards MUST count as 300 (<=500 eligible), NOT 900!
    for bid in ("b", "sex", "int"):
        await _seed_user(db, uid, board_id=bid, balance=0.0, active_items={"dirty_balance": 300.0})

    ok, txt, data = await hle.process_borrow_loan(db, uid, 1000, board_id="b")
    assert ok is True, f"Expected eligible user (300 dirty mirrored) to borrow, got: {txt}"
    assert data["owed"] == 1200

    # 600 dirty on a sibling row MUST still reject
    uid2 = 82002
    await _seed_user(db, uid2, board_id="b", balance=0.0, active_items={"dirty_balance": 100.0})
    await _seed_user(db, uid2, board_id="sex", balance=0.0, active_items={"dirty_balance": 600.0})
    ok2, _, data2 = await hle.process_borrow_loan(db, uid2, 1000, board_id="b")
    assert ok2 is False
    assert data2["error"] == "balance_too_high"


@pytest.mark.asyncio
async def test_resolve_heist_masks_member_isolated_mid_lobby(isolated_test_db):
    db = isolated_test_db
    u1, u2 = 82101, 82102
    await _seed_user(db, u1, balance=1000.0, is_isolated=1)
    await _seed_user(db, u2, balance=1000.0, is_isolated=0)
    lid = "heist_iso_test"
    lobby = hle.HeistLobby(lid, -100, u1, f"Анон [{get_anon_id(u1)}]", "b", message_id=10)
    lobby.participants.append(u2)
    lobby.participant_names[u2] = f"Анон [{get_anon_id(u2)}]"
    hle.active_heist_lobbies[lid] = lobby
    hle.chat_active_heist[-100] = lid

    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    res = await hle.resolve_heist(lid, bot=bot, db=db, force_win=True, custom_loot_pool=500000)
    assert res["status"] == "won"
    posted = bot.edit_message_text.call_args.kwargs["text"]
    assert get_anon_id(u1) not in posted
    assert get_anon_id(u2) in posted


# =============================================================================
# 3. ny_event_engine: Jan 1 -> Jan 2 -> Jan 7 phases, charge stacking, channel guard
# =============================================================================


def test_ny_event_phase_boundaries_2027(monkeypatch):
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    assert season_config.get_ny_event_phase(datetime(2027, 1, 1, 5, 59, tzinfo=MSK).timestamp()) == "nye"
    assert season_config.get_ny_event_phase(datetime(2027, 1, 1, 10, 0, tzinfo=MSK).timestamp()) == "hangover"
    assert season_config.get_ny_event_phase(datetime(2027, 1, 2, 4, 0, tzinfo=MSK).timestamp()) == "holidays"
    assert season_config.get_ny_event_phase(datetime(2027, 1, 6, 12, 0, tzinfo=MSK).timestamp()) == "closing"
    assert season_config.get_ny_event_phase(datetime(2027, 1, 7, 4, 0, tzinfo=MSK).timestamp()) == "off"


@pytest.mark.asyncio
async def test_ny_gift_increments_pills_and_shit_charges_and_blocks_channel_leak(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    uid = 83001
    now_ts = datetime(2027, 1, 2, 12, 0, tzinfo=MSK).timestamp()
    await _seed_user(
        db, uid, board_id="b", balance=100.0, posts_count=10,
        active_items={"pills_gun": True, "pills_count": 2, "shit_gun": True, "shit_charges": 19, "extinguisher_obep": True, "extinguisher_obep_charges": 3},
    )
    await _seed_user(db, uid, board_id="sex", balance=0.0, posts_count=0, active_items={})
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '100000') "
        "ON CONFLICT(key) DO UPDATE SET value = '100000'"
    )
    for i in range(4):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', ?, '{\"text\":\"hi\"}', ?, 0)",
            (uid, now_ts - 100 - i),
        )
    await db.commit()

    # Tapping ny:claim_gift inside a public channel MUST send to DM, never channel!
    cb = _make_cb(uid, "ny:claim_gift", chat_type="channel", chat_id=-1002827087363)
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("ny_event_engine.time.time", return_value=now_ts):
        await ny_event_engine.cb_ny_claim_gift(cb, board_id="b")

    cb.message.answer.assert_not_awaited()
    cb.bot.send_message.assert_awaited_once()
    assert cb.bot.send_message.call_args.args[0] == uid

    async with db.execute("SELECT board_id, active_items FROM Users WHERE user_id = ?", (uid,)) as cur:
        rows = {b: json.loads(raw) for b, raw in await cur.fetchall()}
    assert rows["b"]["pills_count"] == 3 and rows["sex"]["pills_count"] == 3
    assert rows["b"]["shit_charges"] == 20 and rows["sex"]["shit_charges"] == 20
    assert rows["b"]["extinguisher_obep_charges"] == 3


# =============================================================================
# 4. court_engine: 0-post voter brigade blocked + mid-trial isolation skips mute
# =============================================================================


@pytest.mark.asyncio
async def test_court_blocks_zero_post_voter_and_skips_mute_if_isolated(isolated_test_db):
    db = isolated_test_db
    court_engine._active_trials.clear()
    court_engine._board_active_trial.clear()
    initiator, defendant, alt0 = 84001, 84002, 84003
    v1, v2, v3 = 84004, 84005, 84006
    await _seed_user(db, initiator, balance=500, posts_count=10)
    await _seed_user(db, defendant, balance=500, posts_count=10, is_isolated=0)
    await _seed_user(db, alt0, balance=500, posts_count=0)
    for vid in (v1, v2, v3):
        await _seed_user(db, vid, balance=500, posts_count=5)

    trial = court_engine.CourtTrial(
        trial_id="simcrt01", board_id="b", post_num=5001,
        defendant_id=defendant, initiator_id=initiator, excerpt="test",
        created_at=time.time(), expires_at=time.time() + 300.0,
    )
    court_engine._active_trials[trial.trial_id] = trial
    court_engine._board_active_trial["b"] = trial.trial_id

    with patch.object(court_engine, "get_pool", AsyncMock(return_value=db)), \
         patch.object(court_engine, "_check_mute_state", AsyncMock(return_value=(False, False))), \
         patch.object(court_engine, "spawn_task", side_effect=lambda coro, name=None: coro.close()):
        cb_alt = _make_cb(alt0, "court:vote:simcrt01:guilty")
        await court_engine.cb_court_action(cb_alt, board_id="b")
        assert alt0 not in trial.votes

        for vid in (v1, v2, v3):
            cb_ok = _make_cb(vid, "court:vote:simcrt01:guilty")
            await court_engine.cb_court_action(cb_ok, board_id="b")
        assert trial.guilty_votes == 3

        # Defendant switches on isolation mid-trial -> guilty verdict MUST skip mute & mask tag!
        await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ?", (defendant,))
        await db.commit()
        with patch.object(court_engine, "_apply_court_mute", AsyncMock()) as mock_mute, \
             patch.object(court_engine, "_resolve_bot_for_board", return_value=None):
            summary = await court_engine.resolve_court_trial("simcrt01", bots=None)
        mock_mute.assert_not_awaited()
        assert summary["isolated_skipped"] is True
        assert summary["muted"] is False
        assert trial.defendant_label == "Анон"
        assert get_anon_id(defendant) not in court_engine._format_result_card(trial, summary)


# =============================================================================
# 5. battle_engine: instrumental swap, group /battle_say delete, GIF/doc filter
# =============================================================================


@pytest.mark.asyncio
async def test_battle_swap_instrumental_group_delete_and_media_filter(isolated_test_db):
    assert battle_engine._swap_anon_numbers_in_verdict("Аноном №1 был слит Анон №2") == "Аноном №2 был слит Анон №1"

    db = isolated_test_db
    battle_engine._active_battles.clear()
    battle_engine._board_active_battle.clear()
    battle_engine._user_active_battle.clear()
    c_id, o_id = 85001, 85002
    await _seed_user(db, c_id, balance=1000, posts_count=10)
    await _seed_user(db, o_id, balance=1000, posts_count=10)
    b = battle_engine.BattleDuel(
        battle_id="simbtl01", board_id="b", post_num=6001,
        challenger_id=c_id, opponent_id=o_id, stake=0, excerpt="test",
        created_at=time.time(), accept_expires_at=time.time() + 180.0,
        submit_expires_at=time.time() + 90.0, status="active",
        prompt_message_ids={(c_id, 111)},
    )
    battle_engine._active_battles[b.battle_id] = b
    battle_engine._board_active_battle["b"] = b.battle_id
    battle_engine._user_active_battle[c_id] = b.battle_id
    battle_engine._user_active_battle[o_id] = b.battle_id

    # Animation reply to prompt MUST be intercepted
    anim_msg = _make_msg(c_id, "", reply_to=SimpleNamespace(chat=SimpleNamespace(id=c_id), message_id=111))
    anim_msg.animation = SimpleNamespace(file_id="gif_1")
    flt = battle_engine.IsActiveBattleReplyFilter()
    assert await flt(anim_msg) is True

    # Group /battle_say attempts message.delete() so punch isn't spoiled in public chat
    grp_say = _make_msg(c_id, "/battle_say секретный панч", chat_type="supergroup", chat_id=-100555)
    with patch.object(battle_engine, "get_pool", AsyncMock(return_value=db)), \
         patch.object(battle_engine, "_check_mute_state", AsyncMock(return_value=(False, False))):
        await battle_engine.cmd_battle_say(grp_say)
    grp_say.delete.assert_awaited_once()
    assert b.challenger_line == "секретный панч"


# =============================================================================
# 6. bet_engine (0 counter-bets refund, even_odd boundary) & wardrobe durability=0
# =============================================================================


@pytest.mark.asyncio
async def test_bet_even_odd_boundary_and_zero_counter_refund(isolated_test_db):
    db = isolated_test_db
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    u1 = 86001
    await _seed_user(db, u1, balance=1000, posts_count=10)
    now = time.time()
    m = bet_engine.BetMarket(
        market_id="simbet01", board_id="b", market_type="even_odd",
        creator_id=u1, question="Чёт или нечёт?", option_a="Чёт", option_b="Нечёт",
        created_at=now, bet_close_at=now + 60.0, expires_at=now + 300.0,
        anchor_post_num=100, target_post_num=115,
    )
    m.bet_sides[u1] = "a"
    m.bet_amounts[u1] = 250
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (115, 'b', ?, '{\"text\":\"x\"}', ?, 0)",
        (u1, 1700000040.9),  # truncates to :40 -> even ("a")
    )
    await db.commit()
    bet_engine._active_markets[m.market_id] = m
    bet_engine._board_active_market["b"] = m.market_id

    with patch.object(bet_engine, "get_pool", AsyncMock(return_value=db)), \
         patch.object(bet_engine, "_resolve_bot_for_board", return_value=None):
        summary = await bet_engine.evaluate_market_step(m.market_id, now=now + 10.0, bots=None)
    assert summary is not None
    assert summary["winner_side"] == "a"
    assert summary["refund_reason"] == "no_losers"
    assert summary["payouts"] == {}
    assert summary["refunds"] == {u1: 250}
    card = bet_engine._format_result_card(m, summary)
    assert "ПОБЕДА" not in card
    assert "Ставки вернули" in card
    assert await get_user_global_balance(db, u1) == 1250.0


def test_wardrobe_broken_zero_durability_disables_defense():
    ai = {
        "owned_hat_helmet": True,
        "hat_helmet_is_permanent": True,
        "equipped_head": "hat_helmet",
        "hat_helmet_durability": 100.0,
    }
    intact = wardrobe_engine.get_wardrobe_total_stats(ai)
    assert intact["total_defense"] > 0
    ok, _ = wardrobe_engine.apply_armor_durability_hit(ai, slot="head", damage_pct=150.0)
    assert ok is True
    assert ai["hat_helmet_durability"] == 0.0
    assert ai["hat_helmet_broken"] is True
    broken = wardrobe_engine.get_wardrobe_total_stats(ai)
    assert broken["total_defense"] == 0
    assert broken["mute_reduction_pct"] == 0
