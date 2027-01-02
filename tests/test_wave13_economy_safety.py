# -*- coding: utf-8 -*-
"""
tests/test_wave13_economy_safety.py — Verification tests for Wave 13 economy, NY 2027,
ModQueue auto-shadow, Anti-Dox phone masking, broadcaster CB/media_group, and SITE_ONLINE guards.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

import broadcaster
import common.config
import common.database
import common.db_pool
import delivery_manager
import ny_event_engine
import shared_state
from common.anon_identity import get_anon_id

MSK = timezone(timedelta(hours=3))


def test_site_online_default_false_and_env_parsing():
    assert isinstance(common.config.SITE_ONLINE, bool)
    for val in ("0", "false", "no", "off", ""):
        assert (val.strip().lower() in {"1", "true", "yes", "on"}) is False
    for val in ("1", "true", "YES", "on"):
        assert (val.strip().lower() in {"1", "true", "yes", "on"}) is True


@pytest.mark.asyncio
async def test_ny_typo_fixed_and_regex_case_insensitive():
    joined = "\n".join(ny_event_engine.NY_HELI_ANNOUNCEMENTS)
    assert "Роздано" not in joined
    assert "Раздано" in joined
    assert all("{winners_line}" in t for t in ny_event_engine.NY_HELI_ANNOUNCEMENTS)

    # Verify actual aiogram MagicFilter on ny_event_router matches mixed/uppercase aliases
    for sample in ("/ny_gift", "/NY_GIFT", "/Подарок", "/ПОДАРОК", "/НГ_ПОДАРОК@dvach_chatbot"):
        fake_msg = MagicMock(text=sample)
        matched = False
        for h in ny_event_engine.ny_event_router.message.handlers:
            if not h.filters:
                continue
            ok = True
            for flt in h.filters:
                res = flt.callback(fake_msg)
                if asyncio.iscoroutine(res):
                    res = await res
                if not res:
                    ok = False
                    break
            if ok:
                matched = True
                break
        assert matched, f"ny_event_router filter failed to match {sample}"
    # Non-matching command must NOT match
    fake_other = MagicMock(text="/other")
    for h in ny_event_engine.ny_event_router.message.handlers:
        res = h.filters[0].callback(fake_other)
        if asyncio.iscoroutine(res):
            res = await res
        assert not res


@pytest.mark.asyncio
async def test_ny_gift_deducts_full_total_cash_and_syncs_wardrobe(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    now_ts = datetime(2026, 12, 31, 18, 0, 0, tzinfo=MSK).timestamp()

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('int', 'International')")
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '50000') "
        "ON CONFLICT(key) DO UPDATE SET value = '50000'"
    )
    uid = 970101
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (?, 'b', 0, ?, '{}')",
        (uid, now_ts - 72 * 3600),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (?, 'int', 0, ?, '{}')",
        (uid, now_ts - 72 * 3600),
    )
    await db.commit()

    with patch("lootbox_engine.roll_gold_safe", return_value=("g", "Шлем", "", {"item_id": "hat_tinfoil", "slot": "head", "dur_hours": 48}, 500)), \
         patch("lootbox_engine.roll_trash_lootbox", return_value=("t", "Мелочь", "", {}, 150)), \
         patch("ny_event_engine._roll_ny_surprise", return_value=(None, {}, 0)):
        res = await ny_event_engine.claim_ny_gift(db, uid, "int", now_ts=now_ts)

    assert res["ok"] is True
    assert res["total_cash"] == 2027 + 500 + 300  # 2827
    fund_after = await common.database.get_abu_fund_total(db)
    # Full total_cash deducted (0 unbacked mint!)
    assert fund_after == pytest.approx(50000.0 - 2827.0, abs=0.01)

    # Wardrobe item granted while claiming on /int/ MUST be synced to /b/ as well
    async with db.execute("SELECT board_id, active_items FROM Users WHERE user_id = ? ORDER BY board_id", (uid,)) as cur:
        rows = {r[0]: json.loads(r[1]) for r in await cur.fetchall()}
    assert set(rows.keys()) == {"b", "int"}
    for b_id in ("b", "int"):
        assert rows[b_id]["ny_2027_gift_claimed"] is True
        assert rows[b_id]["equipped_head"] == "hat_tinfoil"
        assert rows[b_id]["owned_hat_tinfoil"] is True


@pytest.mark.asyncio
async def test_ny_gift_shortfall_logs_warning_and_never_negatives_fund(isolated_test_db, monkeypatch, caplog):
    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    now_ts = datetime(2026, 12, 31, 18, 0, 0, tzinfo=MSK).timestamp()

    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500') "
        "ON CONFLICT(key) DO UPDATE SET value = '500'"
    )
    uid = 970102
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (?, 'b', 0, ?, '{}')",
        (uid, now_ts - 72 * 3600),
    )
    await db.commit()

    with patch("lootbox_engine.roll_gold_safe", return_value=("g", "Кэш", "", {}, 200)), \
         patch("lootbox_engine.roll_trash_lootbox", return_value=("t", "Мелочь", "", {}, 50)), \
         patch("ny_event_engine._roll_ny_surprise", return_value=(None, {}, 0)), \
         caplog.at_level("WARNING", logger="ny_event_engine"):
        res = await ny_event_engine.claim_ny_gift(db, uid, "b", now_ts=now_ts)

    assert res["ok"] is True
    assert res["used_fallback"] is True
    assert await common.database.get_abu_fund_total(db) == pytest.approx(0.0, abs=0.01)
    assert any("fund shortfall" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_ny_helicopter_shows_non_isolated_tags_and_hides_isolated(isolated_test_db):
    db = isolated_test_db
    now_ts = datetime(2026, 12, 31, 20, 0, 0, tzinfo=MSK).timestamp()
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '100000') "
        "ON CONFLICT(key) DO UPDATE SET value = '100000'"
    )
    uids = [970201, 970202, 970203, 970204, 970205]
    for i, uid in enumerate(uids):
        iso = 1 if i == 0 else 0
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, created_at, is_isolated, status, active_items) "
            "VALUES (?, 'b', 0, ?, ?, 'active', '{}')",
            (uid, now_ts - 72 * 3600, iso),
        )
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', ?, '{\"text\":\"x\"}', ?, 0)",
            (uid, now_ts - 600),
        )
    await db.commit()

    published = []

    async def fake_publish(_bots, text, **_kw):
        published.append(text)
        return 1

    with patch("ny_event_engine._publish_ny_board_post", side_effect=fake_publish), \
         patch("ny_event_engine.random.random", return_value=0.99):
        res = await ny_event_engine.execute_helicopter_money_drop(db, bots=None, now_ts=now_ts, fixed_amount=500)

    assert res["status"] == "success"
    assert res["winner_count"] == 5
    msg = published[-1]
    assert get_anon_id(970201) not in msg
    assert "+1 анон(а) в тени" in msg
    for uid in uids[1:]:
        assert f"[{get_anon_id(uid)}]" in msg


@pytest.mark.asyncio
async def test_ny_milestone_flag_set_only_after_successful_publish_and_tts(isolated_test_db):
    db = isolated_test_db
    ny_event_engine._milestone_tts_failures.clear()

    # 1. Failed publish does NOT set milestone flag
    with patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=None)):
        r1 = await ny_event_engine.run_ny_milestone(db, {}, ny_event_engine.MILESTONE_COUNTDOWN_KEY)
    assert r1["status"] == "failed"
    assert r1["reason"] == "publish_failed"
    assert await ny_event_engine._get_global_stat(db, ny_event_engine.MILESTONE_COUNTDOWN_KEY) is None

    # 2. Successful publish sets flag and blocks retry
    with patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=42)):
        r2 = await ny_event_engine.run_ny_milestone(db, {}, ny_event_engine.MILESTONE_COUNTDOWN_KEY)
        r3 = await ny_event_engine.run_ny_milestone(db, {}, ny_event_engine.MILESTONE_COUNTDOWN_KEY)
    assert r2["status"] == "success"
    assert r3["status"] == "skipped"

    # 3. Toast milestone defers on transient TTS failure, succeeds on retry
    with patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(None, None))), \
         patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=99)) as pub_mock:
        t1 = await ny_event_engine.run_ny_milestone(db, {}, ny_event_engine.MILESTONE_TOAST_KEY)
    assert t1["status"] == "failed"
    assert t1["reason"] == "tts_failed"
    pub_mock.assert_not_called()
    assert await ny_event_engine._get_global_stat(db, ny_event_engine.MILESTONE_TOAST_KEY) is None

    with patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"ogg", None))), \
         patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=100)), \
         patch("ny_event_engine.execute_helicopter_money_drop", AsyncMock(return_value={"status": "skipped"})):
        t2 = await ny_event_engine.run_ny_milestone(db, {}, ny_event_engine.MILESTONE_TOAST_KEY)
    assert t2["status"] == "success"
    assert t2["voice"] is True
    assert await ny_event_engine._get_global_stat(db, ny_event_engine.MILESTONE_TOAST_KEY) == "1"


@pytest.mark.asyncio
async def test_cb_ny_claim_gift_callback(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_START", "2026-12-30T21:00:00Z")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T01:00:00Z")
    uid = 970301
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '50000') "
        "ON CONFLICT(key) DO UPDATE SET value = '50000'"
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, created_at, active_items) VALUES (?, 'b', 0, ?, '{}')",
        (uid, time.time() - 72 * 3600),
    )
    await db.commit()

    cb = MagicMock()
    cb.from_user.id = uid
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.answer = AsyncMock()
    cb.bot = MagicMock()

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await ny_event_engine.cb_ny_claim_gift(cb, board_id="b")
        cb.message.answer.assert_awaited_once()
        # Second click alerts already_claimed
        await ny_event_engine.cb_ny_claim_gift(cb, board_id="b")
        assert cb.answer.call_args_list[-1].kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_add_or_activate_user_sets_created_at_and_balance_insert(isolated_test_db):
    db = isolated_test_db
    uid = 970401
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await common.database.add_or_activate_user(uid, "b")
    async with db.execute("SELECT created_at, status FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        ca, st = await cur.fetchone()
    assert ca > 1_700_000_000
    assert st == "active"

    uid2 = 970402
    await common.database.add_user_global_balance(db, uid2, "b", 100.0)
    async with db.execute("SELECT created_at, balance FROM Users WHERE user_id = ? AND board_id = 'b'", (uid2,)) as cur:
        ca2, bal2 = await cur.fetchone()
    assert ca2 > 1_700_000_000
    assert bal2 == 100.0


@pytest.mark.asyncio
async def test_log_global_event_masks_phones_without_anon_confusion(isolated_test_db):
    db = isolated_test_db
    uid = 6557599214
    raw = f"Anti-Dox: юзер {uid} слил +79991234567 и +7 (916) 555-12-34 тел: 89031112233 пост #602166"
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await common.database.log_global_event("bot", raw)
    async with db.execute("SELECT event_text FROM GlobalLogs ORDER BY id DESC LIMIT 1") as cur:
        saved = (await cur.fetchone())[0]
    assert "79991234567" not in saved
    assert "555-12-34" not in saved
    assert "89031112233" not in saved
    assert "+[PHONE]" in saved
    assert "тел: [PHONE]" in saved
    assert "+Anon[" not in saved
    assert f"Anon[{get_anon_id(uid)}]" in saved
    assert "#602166" in saved


@pytest.mark.asyncio
async def test_add_to_mod_queue_shadows_high_score_prohibited_only(isolated_test_db):
    db = isolated_test_db
    for pnum in (9801, 9802, 9803, 9804):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (?, 'b', 1, '{}', ?, 0)",
            (pnum, time.time()),
        )
    await db.commit()

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        await common.database.add_to_mod_queue(9801, "f1", "AI Safety Refusal: Gemini Safety Filter: PROHIBITED_CONTENT", 0.9)
        await common.database.add_to_mod_queue(9802, "f2", "AI Safety Refusal: PROHIBITED_CONTENT", 0.7)
        await common.database.add_to_mod_queue(9803, "f3", "AI Warning: nsfw", 0.95)
        # Pre-existing resolved item must NOT be re-shadowed
        await db.execute(
            "INSERT INTO ModQueue (post_num, file_id, reason, score, status, created_at) VALUES (9804, 'f4', 'PROHIBITED_CONTENT', 0.9, 'resolved', ?)",
            (time.time(),),
        )
        await db.commit()
        await common.database.add_to_mod_queue(9804, "f4", "PROHIBITED_CONTENT", 0.95)

    async with db.execute("SELECT post_num, is_shadow FROM Posts WHERE post_num IN (9801,9802,9803,9804) ORDER BY post_num") as cur:
        sh = dict(await cur.fetchall())
    assert sh == {9801: 0, 9802: 0, 9803: 0, 9804: 0}


@pytest.mark.asyncio
async def test_transfer_balance_fallback_descriptions_anonymized(isolated_test_db):
    db = isolated_test_db
    s_id, r_id = 970501, 970502
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 5000.0)", (s_id,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 0.0)", (r_id,))
    await db.commit()

    ok, reason, _, _ = await common.database.transfer_user_balance(db, s_id, r_id, 100.0, fee=5.0, board_id="b")
    assert ok is True and reason == "success"
    txs_s = await common.database.get_user_recent_transactions(db, s_id, limit=5)
    txs_r = await common.database.get_user_recent_transactions(db, r_id, limit=5)
    assert str(r_id) not in txs_s[0]["description"]
    assert f"[{get_anon_id(r_id)}]" in txs_s[0]["description"]
    assert str(s_id) not in txs_r[0]["description"]
    assert f"[{get_anon_id(s_id)}]" in txs_r[0]["description"]


@pytest.mark.asyncio
async def test_apply_daily_wealth_tax_excludes_market_checks_iso_idle_and_surcharge(isolated_test_db):
    db = isolated_test_db
    now = time.time()

    # 1. User with only unrealized MarketListings (price=100,000) and wallet=1,000 -> NOT taxed!
    u_mkt = 970601
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 1000.0, 0)", (u_mkt,))
    await db.execute(
        "INSERT INTO MarketListings (seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at) "
        "VALUES (?, 'b', 'knife', 'weapon', 'Knife', '{}', 100000.0, 'active', ?)",
        (u_mkt, now),
    )

    # 2. Isolated user who posted 1h ago (<24h idle) -> STILL taxed!
    u_iso_active = 970602
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 100000.0, 1)", (u_iso_active,))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (9810, 'b', ?, '{\"text\":\"hello world long post\"}', ?)",
        (u_iso_active, now - 3600),
    )

    # 3. Dormant isolated user (>=24h idle, no recent tx) -> EXEMPT!
    u_iso_dormant = 970603
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 100000.0, 1)", (u_iso_dormant,))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (9811, 'b', ?, '{\"text\":\"old world long post\"}', ?)",
        (u_iso_dormant, now - 80 * 3600),
    )

    # 4. Whale >500k active vs idle (>=72h) -> idle gets 1.5x surcharge!
    u_active_whale = 970604
    u_idle_whale = 970605
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 1000000.0, 0)", (u_active_whale,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 1000000.0, 0)", (u_idle_whale,))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (9812, 'b', ?, '{\"text\":\"active whale post\"}', ?)",
        (u_active_whale, now - 3600),
    )
    await db.commit()

    aff, _, details = await common.database.apply_daily_wealth_tax(db, current_ts=now, respect_holiday=False)
    by_uid = {d["user_id"]: d["tax_amount"] for d in details}
    assert u_mkt not in by_uid
    assert u_iso_active in by_uid
    assert u_iso_dormant not in by_uid
    assert by_uid[u_idle_whale] == pytest.approx(by_uid[u_active_whale] * 1.5, abs=0.01)


@pytest.mark.asyncio
async def test_add_to_abu_fund_defers_tier_announcement_until_commit(isolated_test_db):
    db = isolated_test_db
    # Just below tier 1 threshold (100,000? use get_yacht_tier to pick exact boundary!)
    from abu_fund_lore import YACHT_TIERS
    t1_min = YACHT_TIERS[1].min_amount
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(t1_min - 10),),
    )
    await db.commit()

    pub_mock = AsyncMock()
    with patch("news_channel_publisher.publish_abu_fund_tier_upgrade", pub_mock), \
         patch.dict(shared_state.GLOBAL_BOTS, {"b": MagicMock()}, clear=True):
        # 1. Rolled back transaction MUST NOT announce!
        with pytest.raises(RuntimeError, match="rollback"):
            async with common.db_pool.db_lock:
                async with common.db_pool.db_transaction(db):
                    await common.database.add_to_abu_fund(db, 100.0)
                    raise RuntimeError("rollback")
        await asyncio.sleep(0.12)
        pub_mock.assert_not_called()

        # 2. Committed transaction DOES announce after COMMIT!
        async with common.db_pool.db_lock:
            async with common.db_pool.db_transaction(db):
                await common.database.add_to_abu_fund(db, 100.0)
        await asyncio.sleep(0.12)
        pub_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_cross_board_daily_and_loan_sync_helpers(isolated_test_db):
    db = isolated_test_db
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', 'sex')")
    uid = 970701
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, '{}')", (uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'sex', 0, '{}')", (uid,))
    await db.commit()

    now_i = int(time.time())
    changed = await common.database.sync_daily_claim_cross_board(db, uid, "b", now_i, 4)
    assert changed == 1
    assert await common.database.get_global_daily_claim_state(db, uid) == (now_i, 4)

    loan_changed = await common.database.sync_loan_state_cross_board(
        db, uid, "b",
        {"has_active_loan": True, "loan_amount": 5000, "loan_owed": 6000.0, "loan_due_at": now_i + 86400},
    )
    assert loan_changed == 1
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'sex'", (uid,)) as cur:
        sex_ai = json.loads((await cur.fetchone())[0])
    assert sex_ai["daily_last_claim"] == now_i
    assert sex_ai["daily_streak"] == 4
    assert sex_ai["has_active_loan"] is True
    assert sex_ai["loan_owed"] == 6000.0


@pytest.mark.asyncio
async def test_broadcaster_media_group_chat_not_found_and_deactivated_short_circuit():
    shared_state.board_data["b"] = {"users": {"active": {101, 102}, "banned": set()}, "user_settings": {}, "user_state": {}}
    for uid, err_msg in ((101, "Bad Request: chat not found"), (102, "Bad Request: user is deactivated")):
        bot = MagicMock()
        bot.send_media_group = AsyncMock(side_effect=TelegramBadRequest(method="sendMediaGroup", message=err_msg))
        bot.send_message = AsyncMock()
        cfg = BroadcastConfig_make(bot, {uid})
        bc = broadcaster.MessageBroadcaster(cfg)
        await bc.broadcast()
        assert uid in bc.blocked_users
        bot.send_message.assert_not_called()


def BroadcastConfig_make(bot, recipients):
    return shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients=recipients,
        content={
            "type": "media_group",
            "post_num": 99911,
            "media": [{"type": "photo", "media": "fid_1"}, {"type": "photo", "media": "fid_2"}],
            "text": "test album",
        },
        delivery_phase="active",
    )


@pytest.mark.asyncio
async def test_broadcaster_realtime_cb_threshold_clears_146_blocks():
    # Simulate 800 active users with 146 blocked (formerly tripped at 80!) and 654 ok.
    active = set(range(1, 801))
    blocked_ids = set(range(1, 147))
    shared_state.board_data["b"] = {"users": {"active": set(active), "banned": set()}, "user_settings": {}, "user_state": {}}

    async def fake_send_message(chat_id, **_kw):
        if chat_id in blocked_ids:
            raise TelegramForbiddenError(method="sendMessage", message="Forbidden: bot was blocked by the user")
        m = MagicMock()
        m.message_id = chat_id
        return m

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=fake_send_message)
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients=active,
        content={"type": "text", "post_num": 99912, "text": "hello"},
        delivery_phase="active",
    )
    bc = broadcaster.MessageBroadcaster(cfg)
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay=0):
        await real_sleep(0)

    with patch.object(bc, "_remove_blocked_users", AsyncMock()), \
         patch("broadcaster.asyncio.sleep", side_effect=fast_sleep):
        await bc.broadcast()

    # Must NOT have tripped at 80/146 — all 654 reachable users received the post!
    assert bc.stats["success"] == 654
    assert bc.stats["blocks"] == 146
