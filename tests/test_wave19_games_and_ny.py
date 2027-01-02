# -*- coding: utf-8 -*-
"""Wave 19 Track 4 edge-case & regression tests (strictly isolated_test_db)."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import battle_engine
import bet_engine
import common.season_config as season_config
import court_engine
import lootbox_engine
import ny_event_engine
import wardrobe_engine
from common.anon_identity import get_anon_id
from common.database import get_abu_fund_total, get_user_global_balance

MSK = timezone(timedelta(hours=3))


async def _seed_user(
    db,
    uid: int,
    board_id: str = "b",
    balance: float = 0.0,
    posts_count: int = 5,
    status: str = "active",
    is_isolated: int = 0,
    active_items: dict | None = None,
    created_at: float | None = None,
):
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, f"/{board_id}/"))
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, is_isolated, active_items, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, board_id) DO UPDATE SET "
        "balance = excluded.balance, posts_count = excluded.posts_count, status = excluded.status, "
        "is_isolated = excluded.is_isolated, active_items = excluded.active_items, created_at = excluded.created_at",
        (uid, board_id, balance, posts_count, status, is_isolated, json.dumps(active_items or {}), created_at),
    )
    await db.commit()


# =============================================================================
# 1. ny_event_engine: correlated subquery fix, cross-board /ny_gift, Jan 7 boundary
# =============================================================================


@pytest.mark.asyncio
async def test_heli_candidate_pool_excludes_banned_without_emptying_active_posters(isolated_test_db):
    db = isolated_test_db
    now_ts = datetime(2027, 1, 2, 12, 0, tzinfo=MSK).timestamp()
    active_poster = 91001
    iso_poster = 91002
    banned_poster = 91003
    old_lurker = 91004

    await _seed_user(db, active_poster, "b", status="active", is_isolated=0)
    await _seed_user(db, iso_poster, "b", status="active", is_isolated=1)
    await _seed_user(db, banned_poster, "b", status="banned", is_isolated=0)
    await _seed_user(db, old_lurker, "b", status="active", is_isolated=0)

    for uid in (active_poster, iso_poster, banned_poster):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', ?, '{\"text\":\"hi\"}', ?, 0)",
            (uid, now_ts - 3600),
        )
    # old_lurker has no post in the last 7d
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', ?, '{\"text\":\"old\"}', ?, 0)",
        (old_lurker, now_ts - 20 * 86400),
    )
    await db.commit()

    pool, iso_ids = await ny_event_engine._fetch_heli_candidate_pool(db, now_ts)
    assert set(pool) == {active_poster, iso_poster}
    assert banned_poster not in pool
    assert old_lurker not in pool
    assert iso_ids == {iso_poster}


@pytest.mark.asyncio
async def test_ny_gift_cross_board_block_across_b_sex_int(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    now_ts = datetime(2027, 1, 2, 15, 0, tzinfo=MSK).timestamp()
    uid = 91101
    for b in ("b", "sex", "int"):
        await _seed_user(db, uid, b, balance=0.0, posts_count=5, created_at=now_ts - 72 * 3600)
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '50000') "
        "ON CONFLICT(key) DO UPDATE SET value = '50000'"
    )
    await db.commit()

    res_first = await ny_event_engine.claim_ny_gift(db, uid, board_id="sex", now_ts=now_ts)
    assert res_first["ok"] is True

    for other_board in ("b", "int", "sex"):
        res_dup = await ny_event_engine.claim_ny_gift(db, uid, board_id=other_board, now_ts=now_ts)
        assert res_dup["ok"] is False
        assert res_dup.get("already_claimed") is True


def test_tax_holiday_and_ny_event_exact_jan7_cutoff(monkeypatch):
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    monkeypatch.setenv("TAX_HOLIDAY_UNTIL", "2027-01-07T01:00:00Z")
    monkeypatch.delenv("TAX_HOLIDAY_FORCE", raising=False)

    before_ts = datetime(2027, 1, 7, 3, 59, 59, tzinfo=MSK).timestamp()
    exact_ts = datetime(2027, 1, 7, 4, 0, 0, tzinfo=MSK).timestamp()
    assert season_config.is_ny_event_active(before_ts) is True
    assert season_config.is_tax_holiday_active(before_ts) is True
    assert season_config.get_ny_event_phase(before_ts) == "closing"
    assert season_config.is_ny_event_active(exact_ts) is False
    assert season_config.is_tax_holiday_active(exact_ts) is False
    assert season_config.get_ny_event_phase(exact_ts) == "off"
    assert season_config.tax_holiday_remaining_str(exact_ts) == ""


# =============================================================================
# 2. battle_engine: judge LLM timeout & voice download timeout fall back cleanly
# =============================================================================


@pytest.mark.asyncio
async def test_battle_judge_and_stt_timeouts_never_hang(isolated_test_db):
    db = isolated_test_db
    c_id, o_id = 92001, 92002
    await _seed_user(db, c_id, "b", balance=1000.0)
    await _seed_user(db, o_id, "b", balance=1000.0)
    battle_engine._active_battles.clear()
    battle_engine._board_active_battle.clear()
    battle_engine._user_active_battle.clear()

    b = battle_engine.BattleDuel(
        battle_id="tmo00001",
        board_id="b",
        post_num=7001,
        challenger_id=c_id,
        opponent_id=o_id,
        stake=200,
        excerpt="test",
        created_at=time.time(),
        accept_expires_at=time.time() + 180.0,
        submit_expires_at=time.time() + 90.0,
        status="active",
        challenger_paid=200,
        opponent_paid=200,
        challenger_line="длинный жесткий панч про модем и подвал",
        opponent_line="привет",
    )
    battle_engine._active_battles[b.battle_id] = b
    battle_engine._board_active_battle["b"] = b.battle_id
    battle_engine._user_active_battle[c_id] = b.battle_id
    battle_engine._user_active_battle[o_id] = b.battle_id

    async def _hang(*_a, **_kw):
        await asyncio.sleep(5.0)

    with (
        patch.object(battle_engine, "BATTLE_JUDGE_TIMEOUT_SEC", 0.05),
        patch("summarize.summarize_text_with_hf", side_effect=_hang),
        patch.object(battle_engine, "get_pool", AsyncMock(return_value=db)),
        patch.object(battle_engine, "_resolve_bot_for_board", return_value=None),
    ):
        summary = await battle_engine.resolve_battle("tmo00001", bots=None)

    assert summary is not None
    assert summary["outcome"] == "challenger"
    assert summary["payout"] == 360
    assert summary["abu_burn"] == 40
    assert "tmo00001" not in battle_engine._active_battles
    assert c_id not in battle_engine._user_active_battle
    assert o_id not in battle_engine._user_active_battle
    assert await get_user_global_balance(db, c_id) == 1360.0

    # Voice download hang returns fallback marker immediately
    fake_bot = MagicMock()
    fake_bot.get_file = AsyncMock(side_effect=_hang)
    fake_msg = MagicMock()
    fake_msg.voice = SimpleNamespace(file_id="vf_hang", duration=5, file_size=1024)
    with patch.object(battle_engine, "BATTLE_STT_TIMEOUT_SEC", 0.05):
        out = await battle_engine._transcribe_voice_for_battle(fake_bot, fake_msg)
    assert out == battle_engine.BATTLE_VOICE_FALLBACK_MARKER


# =============================================================================
# 3. court_engine: isolated_skipped closed card copy, mute failure resilience, refunds
# =============================================================================


@pytest.mark.asyncio
async def test_court_closed_card_isolated_and_mute_failure_safe(isolated_test_db):
    db = isolated_test_db
    court_engine._active_trials.clear()
    court_engine._board_active_trial.clear()
    init_id, def_id, v1, v2, v3 = 93001, 93002, 93003, 93004, 93005
    for uid in (init_id, def_id, v1, v2, v3):
        await _seed_user(db, uid, "b", balance=1000.0, posts_count=10, is_isolated=(1 if uid == def_id else 0))

    trial = court_engine.CourtTrial(
        trial_id="isoct001", board_id="b", post_num=8001,
        defendant_id=def_id, initiator_id=init_id, excerpt="x",
        created_at=time.time(), expires_at=time.time() + 300.0,
        votes={v1: "guilty", v2: "guilty", v3: "innocent"},
        bet_sides={v1: "guilty", v3: "innocent"},
        bet_counts={v1: 1, v3: 1},
    )
    court_engine._active_trials[trial.trial_id] = trial
    court_engine._board_active_trial["b"] = trial.trial_id

    with (
        patch.object(court_engine, "get_pool", AsyncMock(return_value=db)),
        patch.object(court_engine, "_resolve_bot_for_board", return_value=None),
    ):
        summary = await court_engine.resolve_court_trial("isoct001", bots=None)
    assert summary["isolated_skipped"] is True
    assert summary["muted"] is False
    closed_txt = court_engine._format_closed_card_summary(trial, summary)
    assert "самоизоляция, без мута" in closed_txt
    assert "мут 10 мин" not in closed_txt
    assert "isoct001" not in court_engine._active_trials
    # Anti-dodge: winning bettor paid out (500 - 15% = 425), 75 burned
    assert summary["payouts"] == {v1: 425}
    assert summary["abu_burn"] == 75
    assert await get_user_global_balance(db, v1) == 1425.0

    # Mute DB exception must not leave trial stuck or drop verdict summary
    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (def_id,))
    await db.commit()
    t2 = court_engine.CourtTrial(
        trial_id="mutefail", board_id="b", post_num=8002,
        defendant_id=def_id, initiator_id=init_id, excerpt="y",
        created_at=time.time(), expires_at=time.time() + 300.0,
        votes={v1: "guilty", v2: "guilty", v3: "guilty"},
    )
    court_engine._active_trials[t2.trial_id] = t2
    court_engine._board_active_trial["b"] = t2.trial_id
    with (
        patch.object(court_engine, "get_pool", AsyncMock(return_value=db)),
        patch.object(court_engine, "_apply_court_mute", AsyncMock(side_effect=RuntimeError("db locked"))),
        patch.object(court_engine, "_resolve_bot_for_board", return_value=None),
    ):
        s2 = await court_engine.resolve_court_trial("mutefail", bots=None)
    assert s2["outcome"] == "guilty"
    assert s2["muted"] is False
    assert "mutefail" not in court_engine._active_trials


# =============================================================================
# 4. bet_engine: deleted target post rolls forward + empty pot card clean
# =============================================================================


@pytest.mark.asyncio
async def test_bet_even_odd_deleted_target_post_and_empty_pot(isolated_test_db):
    db = isolated_test_db
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    u1 = 94001
    await _seed_user(db, u1, "b", balance=500.0, posts_count=10)
    now = time.time()
    m = bet_engine.BetMarket(
        market_id="delbet01", board_id="b", market_type="even_odd",
        creator_id=u1, question="Чёт/Нечёт?", option_a="Чёт", option_b="Нечёт",
        created_at=now, bet_close_at=now + 60.0, expires_at=now + 300.0,
        anchor_post_num=100, target_post_num=115,
    )
    # Post #115 was deleted; #116 survives with odd second (:41)
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) "
        "VALUES (116, 'b', ?, '{\"text\":\"surviving\"}', ?, 0)",
        (u1, 1700000041.0),
    )
    await db.commit()
    bet_engine._active_markets[m.market_id] = m
    bet_engine._board_active_market["b"] = m.market_id

    with (
        patch.object(bet_engine, "get_pool", AsyncMock(return_value=db)),
        patch.object(bet_engine, "_resolve_bot_for_board", return_value=None),
    ):
        summary = await bet_engine.evaluate_market_step(m.market_id, now=now + 10.0, bots=None)
    assert summary["winner_side"] == "b"
    assert summary["total_pot"] == 0
    assert "#116" in summary["resolution_note"]
    card = bet_engine._format_result_card(m, summary)
    assert "Банк: 0 ₪ (ставок не было)." in card


# =============================================================================
# 5. wardrobe_engine (all 4 slots broken) & lootbox_engine (corrupt pity, burn, scrap)
# =============================================================================


def test_wardrobe_all_four_slots_zero_durability_zeroes_all_stats():
    ai = {
        "owned_hat_helmet": True, "hat_helmet_is_permanent": True, "equipped_head": "hat_helmet", "hat_helmet_durability": 0.0, "hat_helmet_broken": True,
        "owned_body_cyber_suit": True, "body_cyber_suit_is_permanent": True, "equipped_torso": "body_cyber_suit", "body_cyber_suit_durability": 0.0, "body_cyber_suit_broken": True,
        "owned_face_cyber_visor": True, "face_cyber_visor_is_permanent": True, "equipped_face": "face_cyber_visor", "face_cyber_visor_durability": 0.0, "face_cyber_visor_broken": True,
        "owned_feet_golden_sneakers": True, "feet_golden_sneakers_is_permanent": True, "equipped_feet": "feet_golden_sneakers", "feet_golden_sneakers_durability": 0.0, "feet_golden_sneakers_broken": True,
    }
    stats = wardrobe_engine.get_wardrobe_total_stats(ai)
    assert stats["total_defense"] == 0
    assert stats["total_toxicity"] == 0
    assert stats["total_sanity"] == 0
    assert stats["rob_deflect_chance"] == 0.0
    assert stats["evasion_chance"] == 0.0
    assert stats["mute_reduction_pct"] == 0
    assert stats["salary_mult"] == 1.0
    assert stats["cooldown_mult"] == 1.0
    assert stats["casino_bonus_pct"] == 0
    assert stats["work_fine_immunity"] is False
    assert stats["stealth_profile"] is False
    assert stats["active_set_name"] is None
    assert stats["compact_post_icon"] == ""


@pytest.mark.asyncio
async def test_lootbox_corrupt_pity_burn_and_scrap_cap(isolated_test_db):
    db = isolated_test_db
    for bad_val in ("5", None, True, "oops", -3):
        ai = {"lootbox_pity_counter": bad_val}
        pity_txt = lootbox_engine.format_pity_counter(ai)
        assert "Гарант гардероба:" in pity_txt
        t_res = lootbox_engine.roll_trash_lootbox(ai)
        g_res = lootbox_engine.roll_gold_safe(ai)
        assert len(t_res) == 5 and len(g_res) == 5

    # Scrap recovery strictly capped at 60%
    assert lootbox_engine.calculate_scrap_value(1000, max_rate=0.95) == 600
    assert lootbox_engine.calculate_scrap_value(1000, max_rate=0.50) == 500

    # Burn rates: 50% trash/gold, 70% whale
    await lootbox_engine.burn_lootbox_to_abu(db, "trash", donor_id=1)
    assert await get_abu_fund_total(db) == 75.0
    await lootbox_engine.burn_lootbox_to_abu(db, "gold", donor_id=1)
    assert await get_abu_fund_total(db) == 325.0
    await lootbox_engine.burn_lootbox_to_abu(db, "whale", donor_id=1)
    assert await get_abu_fund_total(db) == 35325.0


# =============================================================================
# 6. Regression for L1 main.py patches: 8 lootbox sellable items + watchdog tick
# =============================================================================


def test_main_resolve_lootbox_sellable_covers_all_8_misses_and_skips_junk():
    import main

    cases = [
        ("🔇 Мут-Ган (/shoot на 1 час)!", {"mute_gun": True}, "mute"),
        ("🕶️ Очки Thug Life [на 30 дней]", {"owned_face_thug_glasses": True, "face_thug_glasses_is_permanent": True}, "face_thug_glasses"),
        ("🕶️ Очки Thug Life (на 7 дней)", {"owned_face_thug_glasses": True, "face_thug_glasses_is_permanent": True}, "face_thug_glasses"),
        ("🐱 Неко-Ушки [на 30 дней]", {"owned_hat_cat_ears": True, "hat_cat_ears_is_permanent": True}, "hat_cat_ears"),
        ("👘 Худи с Аской 🌟 [НАВСЕГДА]", {"owned_body_hoodie": True, "body_hoodie_is_permanent": True}, "body_hoodie"),
        ("🥽 Очки Онотоле [на 30 дней]", {"owned_face_wasserman_glasses": True, "face_wasserman_glasses_is_permanent": True}, "face_wasserman_glasses"),
        ("👟 Стоптанные берцы [на 30 дней]", {"owned_feet_sneakers": True, "feet_sneakers_is_permanent": True}, "feet_sneakers"),
        ("🎭 Маска Анонимуса 🌟 [НАВСЕГДА]", {"owned_face_anon_mask": True, "face_anon_mask_is_permanent": True}, "face_anon_mask"),
        ("👘 Мантия Олдфага [на 30 дней]", {"owned_body_dva_ch_mantle": True, "body_dva_ch_mantle_is_permanent": True}, "body_dva_ch_mantle"),
    ]
    for title, items, expected in cases:
        rev = f"🎁 <b>Награда:</b> <b>{title}</b>"
        assert main._resolve_lootbox_sellable_item_id(rev, items) == expected, f"Failed for {title!r}"

    # Pure junk / cash entries must never false-match even with a stocked inventory
    stocked = {
        "mute_gun": True, "knife_gun": True, "pepperspray_gun": True, "partyvan_gun": True,
        "shit_gun": True, "vomit_gun": True, "laxative_gun": True, "pills_count": 1,
        "shield_until": 9999999999, "bribes_count": 1, "tinfoil_until": 9999999999,
        "extinguisher_obep": True, "owned_hat_crown": True, "hat_crown_is_permanent": True,
        "owned_face_thug_glasses": True, "face_thug_glasses_is_permanent": True,
        "owned_hat_cat_ears": True, "hat_cat_ears_is_permanent": True,
        "owned_body_hoodie": True, "body_hoodie_is_permanent": True,
        "owned_face_wasserman_glasses": True, "face_wasserman_glasses_is_permanent": True,
        "owned_feet_sneakers": True, "feet_sneakers_is_permanent": True,
        "owned_face_anon_mask": True, "face_anon_mask_is_permanent": True,
        "owned_body_dva_ch_mantle": True, "body_dva_ch_mantle_is_permanent": True,
        "owned_hat_bag": True, "hat_bag_is_permanent": True,
        "owned_face_clown_nose": True, "face_clown_nose_is_permanent": True,
        "owned_feet_slippers": True, "feet_slippers_is_permanent": True,
    }
    for entry in list(lootbox_engine.TRASH_ITEMS) + list(lootbox_engine.PREMIUM_JUNK):
        rev = f"🎁 <b>Награда:</b> <b>{entry[0]}</b>"
        assert main._resolve_lootbox_sellable_item_id(rev, stocked) is None, f"False match on junk {entry[0]!r}"


def test_main_start_watchdog_refreshes_event_loop_last_tick():
    import main

    fake_thread = MagicMock()
    stale_ts = time.time() - 500.0
    with (
        patch.object(main, "event_loop_stall_watchdog_started", False),
        patch.object(main, "event_loop_last_tick", stale_ts),
        patch.object(main.threading, "Thread", return_value=fake_thread),
    ):
        before = time.time()
        main.start_event_loop_stall_watchdog()
        assert main.event_loop_last_tick >= before
        fake_thread.start.assert_called_once()
