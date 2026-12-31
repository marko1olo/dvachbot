# -*- coding: utf-8 -*-
"""Tests for NY 2027 event engine, tax holiday wiring, /chad_hit, banner category, and isolation masking."""

import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import auction_engine
import banner_manager
import common.database
import daily_abu_airdrop_engine
import lootbox_engine
import new_modes
import ny_event_engine
import weekly_airdrop_engine
import whale_economy_engine
import witching_hour

MSK = timezone(timedelta(hours=3))


def test_newyear_banner_category_and_holiday_copy():
    banner_manager.reload_banners()
    assert "newyear" in banner_manager.CATEGORY_PATTERNS
    assert banner_manager.CATEGORY_PATTERNS["newyear"] == ["snowy", "winter", "snow"]
    cands = banner_manager.resolve_category_candidates("newyear")
    assert "newyear" in cands
    ny_pool = banner_manager._CATEGORIZED_BANNERS.get("newyear", [])
    assert len(ny_pool) >= 5
    assert any("snow" in fn.lower() or "winter" in fn.lower() for fn in ny_pool)

    # Holiday copy has zero soy/RUB and retains dirty /b/ tone
    assert len(new_modes._HOLIDAY_TOASTS) >= 5
    assert len(new_modes._HOLIDAY_CHAOS) >= 5
    joined = " ".join(new_modes._HOLIDAY_TOASTS + new_modes._HOLIDAY_CHAOS).lower()
    assert "хуй" in joined or "ебаш" in joined or "блядь" in joined
    assert "₽" not in joined


def test_witching_hour_drunk_moroz_variant(monkeypatch):
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    nye_ts = datetime(2026, 12, 31, 23, 30, 0, tzinfo=MSK).timestamp()
    prompt, pastas, is_moroz = witching_hour._build_ghost_prompt_and_fallback(nye_ts)
    assert is_moroz is True
    assert "Дед Мороз" in prompt
    assert pastas is witching_hour.NY_DRUNK_MOROZ_PASTAS

    normal_ts = datetime(2026, 11, 10, 3, 0, 0, tzinfo=MSK).timestamp()
    _, pastas_norm, is_moroz_norm = witching_hour._build_ghost_prompt_and_fallback(normal_ts)
    assert is_moroz_norm is False
    assert pastas_norm is witching_hour.WITCHING_HOUR_CREEPY_PASTAS


def test_tax_holiday_zeroes_wealth_tax(monkeypatch):
    monkeypatch.setenv("TAX_HOLIDAY_FORCE", "1")
    assert whale_economy_engine.calculate_wealth_tax(5_000_000.0, idle_hours=100.0) == 0.0
    monkeypatch.setenv("TAX_HOLIDAY_FORCE", "0")
    assert whale_economy_engine.calculate_wealth_tax(1_000_000.0, idle_hours=0.0) == 25_000.0


@pytest.mark.asyncio
async def test_process_daily_wealth_tax_skipped_during_tax_holiday(isolated_test_db, monkeypatch):
    db = isolated_test_db
    await common.database.add_user_global_balance(db, 991001, "b", 1_000_000.0)
    monkeypatch.setenv("TAX_HOLIDAY_FORCE", "1")
    res = await whale_economy_engine.process_daily_wealth_tax(db)
    assert res["tax_holiday"] is True
    assert res["affected_users"] == 0
    assert res["total_tax_collected"] == 0.0
    assert await common.database.get_user_global_balance(db, 991001) == 1_000_000.0


@pytest.mark.asyncio
async def test_ny_gift_idempotency_antisybil_and_fallback(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    now_ts = datetime(2026, 12, 31, 18, 0, 0, tzinfo=MSK).timestamp()

    # Seed low fund to test soft fallback (1000 instead of 2027)
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500') "
        "ON CONFLICT(key) DO UPDATE SET value = '500'"
    )
    # Sybil user: 0 posts, brand-new account
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (91001, 'b', 0, ?, '{}')",
        (now_ts - 600,),
    )
    # Eligible via posts (3 non-shadow posts) on two boards (ensure second board row exists for FK)
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('int', 'International')")
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (91002, 'b', 0, ?, '{}')",
        (now_ts - 600,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (91002, 'int', 0, ?, '{}')",
        (now_ts - 600,),
    )
    for i in range(3):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', 91002, '{\"text\":\"x\"}', ?, 0)",
            (now_ts - 100 - i,),
        )
    # Eligible via account age >= 48h
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (91003, 'b', 0, ?, '{}')",
        (now_ts - 72 * 3600,),
    )
    await db.commit()

    res_sybil = await ny_event_engine.claim_ny_gift(db, 91001, "b", now_ts=now_ts)
    assert res_sybil["ok"] is False
    assert "Анти-твинк" in res_sybil["error"]

    res_posts = await ny_event_engine.claim_ny_gift(db, 91002, "b", now_ts=now_ts)
    assert res_posts["ok"] is True
    assert res_posts["base_cash"] == 1000
    assert res_posts["used_fallback"] is True

    # Cross-board double-claim blocked!
    res_dup = await ny_event_engine.claim_ny_gift(db, 91002, "int", now_ts=now_ts)
    assert res_dup["ok"] is False
    assert res_dup.get("already_claimed") is True

    # Verify goodies granted + flag synced across boards
    async with db.execute("SELECT board_id, active_items FROM Users WHERE user_id = 91002") as cur:
        rows = await cur.fetchall()
        assert len(rows) == 2
        for _, raw_ai in rows:
            ai = json.loads(raw_ai)
            assert ai["ny_2027_gift_claimed"] is True
            assert ai["pills_gun"] is True
            assert ai["shit_gun"] is True
            assert ai["extinguisher_obep"] is True

    # Raise fund -> full 2 027 ₪ base cash for 91003
    await db.execute("UPDATE GlobalStats SET value = '50000' WHERE key = 'abu_yacht_fund'")
    await db.commit()
    res_age = await ny_event_engine.claim_ny_gift(db, 91003, "b", now_ts=now_ts)
    assert res_age["ok"] is True
    assert res_age["base_cash"] == 2027
    assert res_age["used_fallback"] is False


@pytest.mark.asyncio
async def test_auto_ny_gift_wave_once_and_helicopter_and_milestones(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    now_ts = datetime(2026, 12, 31, 23, 59, 0, tzinfo=MSK).timestamp()

    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500000') "
        "ON CONFLICT(key) DO UPDATE SET value = '500000'"
    )
    for uid in range(92001, 92008):
        iso = 1 if uid == 92001 else 0
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, created_at, is_isolated, status, active_items) "
            "VALUES (?, 'b', 0, ?, ?, 'active', '{}')",
            (uid, now_ts - 72 * 3600, iso),
        )
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', ?, '{\"text\":\"hi\"}', ?, 0)",
            (uid, now_ts - 3600),
        )
    # Banned user must be skipped
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, status, active_items) VALUES (92999, 'b', 0, ?, 'banned', '{}')",
        (now_ts - 72 * 3600,),
    )
    await db.commit()

    mock_bot = MagicMock()
    mock_bot.id = 123456
    mock_bot.send_message = AsyncMock()
    bots = {"b": mock_bot}
    published_texts = []

    async def fake_publish(_bots, text, **_kw):
        published_texts.append(text)
        return len(published_texts)

    with patch("ny_event_engine._publish_ny_board_post", side_effect=fake_publish):
        w1 = await ny_event_engine.run_auto_ny_gift_wave(db, bots, now_ts=now_ts)
        assert w1["status"] == "success"
        assert w1["granted_count"] == 7
        assert any("/ny_gift" in t for t in published_texts)

        # Second call blocked by ny_2027_auto_gift_done
        w2 = await ny_event_engine.run_auto_ny_gift_wave(db, bots, now_ts=now_ts)
        assert w2["status"] == "skipped"
        assert w2["reason"] == "already_done"

        # Manual /ny_gift after auto-wave blocked (no double claim)
        dup = await ny_event_engine.claim_ny_gift(db, 92002, "b", now_ts=now_ts)
        assert dup["ok"] is False and dup.get("already_claimed") is True

        # Helicopter drop never exposes isolated anon hash
        from common.anon_identity import get_anon_id
        heli = await ny_event_engine.execute_helicopter_money_drop(db, bots, now_ts=now_ts)
        assert heli["status"] == "success"
        assert 5 <= heli["winner_count"] <= 7
        assert get_anon_id(92001) not in published_texts[-1]

        # Milestone 23:59 fires voice toast + 2027 bonus drop exactly once
        with patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"oggbytes", None))):
            ms1 = await ny_event_engine.run_ny_milestone(db, bots, ny_event_engine.MILESTONE_TOAST_KEY, now_ts=now_ts)
            assert ms1["status"] == "success"
            assert ms1["voice"] is True
            ms2 = await ny_event_engine.run_ny_milestone(db, bots, ny_event_engine.MILESTONE_TOAST_KEY, now_ts=now_ts)
            assert ms2["status"] == "skipped"


def test_daily_airdrop_ny_boost(monkeypatch):
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    pool = list(range(1, 35))
    with patch("daily_abu_airdrop_engine._is_ny_event_active", return_value=True), \
         patch("daily_abu_airdrop_engine.random.randint", return_value=25) as m_ri:
        winners = daily_abu_airdrop_engine.pick_daily_winners(pool)
        assert len(winners) == 25
        m_ri.assert_called_with(daily_abu_airdrop_engine.DAILY_WINNER_COUNT_MIN, daily_abu_airdrop_engine.DAILY_NY_WINNER_COUNT_MAX)


def test_weekly_airdrop_masks_isolated_users():
    from common.anon_identity import get_anon_id
    iso_uid = 93001
    norm_uid = 93002
    txt = weekly_airdrop_engine.format_airdrop_board_announcement(
        total_pool=100_000,
        total_recipients=2,
        total_posts_week=10,
        top_allocations=[
            {"user_id": iso_uid, "posts_count": 6, "payout": 60_000, "is_isolated": True},
            {"user_id": norm_uid, "posts_count": 4, "payout": 40_000, "is_isolated": False},
        ],
    )
    assert get_anon_id(iso_uid) not in txt
    assert "[<code>Анон</code>]" in txt
    assert get_anon_id(norm_uid) in txt


def test_lootbox_never_emits_titles_or_pin_vouchers():
    for _ in range(500):
        _, _, _, payload_t, _ = lootbox_engine.roll_trash_lootbox({})
        _, _, _, payload_g, _ = lootbox_engine.roll_gold_safe({})
        for p in (payload_t, payload_g):
            assert "grant_title" not in p
            assert "pin_vouchers" not in p
            assert "vip_pin_voucher" not in p
    ai, _, _ = lootbox_engine.apply_lootbox_reward({}, {"grant_title": "[Test]", "pin_vouchers": 5, "vip_pin_voucher": True}, 0)
    assert "custom_title" not in ai
    assert "pin_vouchers" not in ai
    assert "vip_pin_voucher" not in ai


@pytest.mark.asyncio
async def test_chad_hit_consumes_voucher_anonymously_and_respects_amulet(isolated_test_db):
    db = isolated_test_db
    caller_id = 94001
    target_id = 94002
    amulet_target_id = 94003

    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, ?)",
        (caller_id, json.dumps({"cyberchad_hit_vouchers": 1})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, '{}')",
        (target_id,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, ?)",
        (amulet_target_id, json.dumps({"cyberchad_amulet": True, "cyberchad_amulet_enabled": True, "cyberchad_amulet_expires": int(time.time()) + 3600})),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (5551, 'b', ?, '{\"text\":\"кринж\"}', ?)",
        (target_id, time.time()),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (5552, 'b', ?, '{\"text\":\"свой\"}', ?)",
        (amulet_target_id, time.time()),
    )
    await db.execute(
        "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (5551, ?, 701), (5552, ?, 702)",
        (caller_id, caller_id),
    )
    await db.commit()

    def _make_msg(reply_mid: int):
        m = MagicMock()
        m.board_id = "b"
        m.from_user.id = caller_id
        m.text = "/chad_hit"
        m.bot = MagicMock()
        m.reply_to_message = MagicMock()
        m.reply_to_message.message_id = reply_mid
        m.reply_to_message.text = "пост"
        m.reply_to_message.from_user = None
        m.reply = AsyncMock()
        return m

    captured_params = []

    async def fake_process(params):
        captured_params.append(params)

    with patch("auction_engine.get_pool", AsyncMock(return_value=db)), \
         patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)), \
         patch("summarize.summarize_text_with_hf", AsyncMock(return_value="Ебать ты кринж высрал, иди поспи.")), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"oggdata", None))), \
         patch("post_processor.process_new_post", side_effect=fake_process):

        # 1. Blocked by target's cyberchad_amulet — voucher preserved!
        m_amulet = _make_msg(702)
        await auction_engine.cmd_chad_hit(m_amulet, board_id="b")
        assert "Оберег" in m_amulet.reply.call_args[0][0]
        assert len(captured_params) == 0

        # 2. Normal hit succeeds anonymously (user_id == 0!) and consumes voucher
        m_hit = _make_msg(701)
        await auction_engine.cmd_chad_hit(m_hit, board_id="b")
        assert len(captured_params) == 1
        assert captured_params[0].user_id == 0
        assert captured_params[0].content["type"] == "voice"
        assert str(caller_id) not in captured_params[0].content["caption"]

        async with db.execute("SELECT active_items FROM Users WHERE user_id = ?", (caller_id,)) as cur:
            ai = json.loads((await cur.fetchone())[0])
            assert not ai.get("cyberchad_hit_vouchers")


@pytest.mark.asyncio
async def test_auto_ny_gift_wave_chunks_lock_release_and_idempotency(isolated_test_db, monkeypatch):
    import asyncio as _asyncio
    import common.db_pool as db_pool_mod

    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    now_ts = datetime(2026, 12, 31, 18, 0, 0, tzinfo=MSK).timestamp()

    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500000') "
        "ON CONFLICT(key) DO UPDATE SET value = '500000'"
    )
    # 32 eligible users (> 2 chunks of 15)
    for uid in range(95001, 95033):
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, created_at, status, active_items) "
            "VALUES (?, 'b', 0, ?, 'active', '{}')",
            (uid, now_ts - 72 * 3600),
        )
    # 1 ineligible sybil user
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, status, active_items) "
        "VALUES (95090, 'b', 0, ?, 'active', '{}')",
        (now_ts - 600,),
    )
    # 1 already-claimed eligible user
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, status, active_items) "
        "VALUES (95091, 'b', 0, ?, 'active', ?)",
        (now_ts - 72 * 3600, json.dumps({"ny_2027_gift_claimed": True})),
    )
    await db.commit()

    yield_lock_states = []
    real_sleep = _asyncio.sleep

    async def spy_sleep(delay):
        if delay == 0:
            yield_lock_states.append(db_pool_mod.db_lock.is_owned_by_current_task())
        await real_sleep(0)

    with patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=1)), \
         patch("ny_event_engine.asyncio.sleep", side_effect=spy_sleep):
        w1 = await ny_event_engine.run_auto_ny_gift_wave(db, bots=None, now_ts=now_ts)

    assert w1["status"] == "success"
    assert w1["granted_count"] == 32
    assert w1["skipped_count"] == 2
    assert w1["failed_count"] == 0
    # 34 candidates / chunk size 15 -> 3 chunks, lock released on every yield
    assert len(yield_lock_states) == 3
    assert all(owned is False for owned in yield_lock_states)

    bal_before_retry = await common.database.get_user_global_balance(db, 95001)
    assert bal_before_retry >= ny_event_engine.NY_GIFT_BASE_CASH

    # Simulate partial crash retry: flag removed + 1 new eligible user added
    await db.execute("DELETE FROM GlobalStats WHERE key = ?", (ny_event_engine.NY_AUTO_GIFT_DONE_KEY,))
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, status, active_items) "
        "VALUES (95100, 'b', 0, ?, 'active', '{}')",
        (now_ts - 72 * 3600,),
    )
    await db.commit()

    with patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=2)), \
         patch("ny_event_engine.asyncio.sleep", side_effect=spy_sleep):
        w2 = await ny_event_engine.run_auto_ny_gift_wave(db, bots=None, now_ts=now_ts)

    assert w2["status"] == "success"
    assert w2["granted_count"] == 1
    assert w2["skipped_count"] == 34
    assert await common.database.get_user_global_balance(db, 95001) == bal_before_retry
    assert await common.database.get_user_global_balance(db, 95100) >= ny_event_engine.NY_GIFT_BASE_CASH


@pytest.mark.asyncio
async def test_ny_event_scheduler_retries_auto_wave_after_failure(isolated_test_db):
    import asyncio as _asyncio

    db = isolated_test_db
    base_ts = datetime(2026, 12, 31, 18, 0, 0, tzinfo=MSK).timestamp()
    fake_now = {"ts": base_ts}
    wave_calls = []
    sleep_idx = {"n": 0}

    async def fake_wave(_db, _bots, now_ts=None):
        wave_calls.append(now_ts)
        if len(wave_calls) == 1:
            raise RuntimeError("transient db lock failure")
        return {"status": "success", "granted_count": 1}

    async def fake_sleep(_sec):
        sleep_idx["n"] += 1
        if sleep_idx["n"] == 1:
            return  # initial 25s startup delay
        if sleep_idx["n"] == 2:
            # Advance past retry cooldown so tick 2 retries the wave
            fake_now["ts"] += ny_event_engine.NY_AUTO_GIFT_RETRY_COOLDOWN_SEC + 5
            return
        raise _asyncio.CancelledError()

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch("ny_event_engine._is_ny_event_active", return_value=True), \
         patch("ny_event_engine.run_auto_ny_gift_wave", side_effect=fake_wave), \
         patch("ny_event_engine.time.time", side_effect=lambda: fake_now["ts"]), \
         patch("ny_event_engine.asyncio.sleep", side_effect=fake_sleep):
        with pytest.raises(_asyncio.CancelledError):
            await ny_event_engine.ny_event_scheduler_loop({})

    assert len(wave_calls) == 2


@pytest.mark.asyncio
async def test_milestone_closing_advertises_real_commands_not_wealth_tax(isolated_test_db):
    db = isolated_test_db
    published = []

    async def fake_publish(_bots, text, **_kw):
        published.append(text)
        return 1

    with patch("ny_event_engine._publish_ny_board_post", side_effect=fake_publish):
        res = await ny_event_engine.run_ny_milestone(db, {}, ny_event_engine.MILESTONE_CLOSING_KEY)

    assert res["status"] == "success"
    assert len(published) == 1
    assert "/wealth_tax" not in published[0]
    assert "/raid_oligarch" in published[0]
    assert "/abu_fund" in published[0]


@pytest.mark.asyncio
async def test_helicopter_bonus_trash_logged_and_deducted_from_abu_fund(isolated_test_db):
    db = isolated_test_db
    now_ts = datetime(2026, 12, 31, 20, 0, 0, tzinfo=MSK).timestamp()
    uids = list(range(96001, 96006))

    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '100000') "
        "ON CONFLICT(key) DO UPDATE SET value = '100000'"
    )
    for uid in uids:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, created_at, status, active_items) "
            "VALUES (?, 'b', 0, ?, 'active', '{}')",
            (uid, now_ts - 72 * 3600),
        )
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) "
            "VALUES ('b', ?, '{\"text\":\"x\"}', ?, 0)",
            (uid, now_ts - 600),
        )
    await db.commit()

    def fake_apply(ai, _payload, cash, case_type="trash"):
        return dict(ai), int(cash), None

    with patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=1)), \
         patch("ny_event_engine.random.random", return_value=0.0), \
         patch("lootbox_engine.roll_trash_lootbox", return_value=("t", "Тестовый Кэш", "", {}, 300)), \
         patch("lootbox_engine.apply_lootbox_reward", side_effect=fake_apply):
        res = await ny_event_engine.execute_helicopter_money_drop(
            db, bots=None, now_ts=now_ts, fixed_amount=1000
        )

    assert res["status"] == "success"
    assert res["winner_count"] == 5
    assert res["total_paid"] == 5000
    assert res["bonus_trash_cash"] == 1500
    assert res["bonus_trash_count"] == 5

    # Fund deducted by base + bonus cash (5000 + 1500 = 6500)
    fund_after = await common.database.get_abu_fund_total(db)
    assert fund_after == pytest.approx(93500.0, abs=0.01)

    for uid in uids:
        assert await common.database.get_user_global_balance(db, uid) == pytest.approx(1300.0, abs=0.01)
        txs = await common.database.get_user_recent_transactions(db, uid, limit=10)
        heli_txs = [t for t in txs if t["category"] == "ny_helicopter"]
        assert sorted(t["amount"] for t in heli_txs) == [300.0, 1000.0]

    # Floor guard: fund=10000 (spendable=5000), base=5*1000 exhausts spendable -> bonus cash capped at 0
    await db.execute("UPDATE GlobalStats SET value = '10000' WHERE key = 'abu_yacht_fund'")
    await db.commit()
    with patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=2)), \
         patch("ny_event_engine.random.random", return_value=0.0), \
         patch("lootbox_engine.roll_trash_lootbox", return_value=("t", "Кэш у пола", "", {}, 300)), \
         patch("lootbox_engine.apply_lootbox_reward", side_effect=fake_apply):
        res_floor = await ny_event_engine.execute_helicopter_money_drop(
            db, bots=None, now_ts=now_ts + 10, fixed_amount=1000
        )

    assert res_floor["status"] == "success"
    assert res_floor["total_paid"] == 5000
    assert res_floor["bonus_trash_cash"] == 0
    assert await common.database.get_abu_fund_total(db) == pytest.approx(ny_event_engine.NY_HELI_MIN_FUND_FLOOR, abs=0.01)
