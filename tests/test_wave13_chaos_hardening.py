# -*- coding: utf-8 -*-
"""Wave 13 hardening & viral 1-tap tests for court_engine, bet_engine, and battle_engine."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import battle_engine
import bet_engine
import court_engine
from common.database import get_user_global_balance
from common.db_pool import db_transaction


@pytest.fixture(autouse=True)
def _reset_all_chaos_state():
    for eng in (court_engine, bet_engine, battle_engine):
        for attr in (
            "_active_trials", "_board_active_trial", "_user_court_cooldowns", "_defendant_court_cooldowns",
            "_active_markets", "_board_active_market", "_user_bet_cooldowns", "_recent_results",
            "_active_battles", "_board_active_battle", "_user_active_battle", "_user_battle_cooldowns",
        ):
            obj = getattr(eng, attr, None)
            if isinstance(obj, dict):
                obj.clear()
    battle_engine._in_flight_battle_callers.clear()
    bet_engine._autoseed_rotation_idx = 0
    yield
    for eng in (court_engine, bet_engine, battle_engine):
        for attr in ("_active_trials", "_active_markets", "_active_battles"):
            mapping = getattr(eng, attr, {})
            for item in list(mapping.values()):
                for t_attr in ("timer_task", "poll_task"):
                    task = getattr(item, t_attr, None)
                    if task and not task.done():
                        task.cancel()
                mapping.clear()


async def _seed_user(db, uid: int, balance: float = 1000.0, board_id: str = "b", is_isolated: int = 0, posts_count: int = 10) -> None:
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Boards (board_id, name) VALUES (?, ?) ON CONFLICT(board_id) DO NOTHING",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, is_isolated, posts_count) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, board_id) DO UPDATE SET balance = ?, is_isolated = ?, posts_count = ?",
            (uid, board_id, balance, is_isolated, posts_count, balance, is_isolated, posts_count),
        )


async def _seed_post(db, post_num: int, author_id: int, *, board_id: str = "b", content: dict | None = None, ts: float | None = None) -> None:
    raw = json.dumps(content or {"type": "text", "text": f"post {post_num}"}, ensure_ascii=False)
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Boards (board_id, name) VALUES (?, ?) ON CONFLICT(board_id) DO NOTHING",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, text_content, timestamp) "
            "VALUES (?, ?, 't1', ?, ?, ?, ?)",
            (post_num, board_id, author_id, raw, f"post {post_num}", ts if ts is not None else time.time()),
        )


def _make_cb(uid: int, data: str, chat_id: int | None = None, msg_id: int = 555) -> MagicMock:
    cid = chat_id if chat_id is not None else uid
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid, is_bot=False, username=f"u_{uid}")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock(side_effect=lambda chat_id, **kw: SimpleNamespace(
        chat=SimpleNamespace(id=chat_id), message_id=9000 + (chat_id % 100),
    ))
    cb.bot.edit_message_text = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=cid)
    cb.message.message_id = msg_id
    cb.message.answer = AsyncMock(return_value=SimpleNamespace(chat=SimpleNamespace(id=cid), message_id=msg_id + 1))
    cb.message.edit_text = AsyncMock()
    return cb


@pytest.mark.asyncio
async def test_1_court_initiator_self_bet_cap_and_no_quorum_refund(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 2000.0, posts_count=10)
    await _seed_user(db, 2002, 500.0, posts_count=10)
    await _seed_post(db, 640577, 2002, content={"type": "text", "text": "ragebait"})

    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        cb_q = _make_cb(1001, "court:quick:640577")
        await court_engine.cb_court_quick(cb_q, board_id="b")
        assert len(court_engine._active_trials) == 1
        trial = next(iter(court_engine._active_trials.values()))

        # Initiator tries 4 self-bets -> capped strictly at 1 (250 ₪)
        for _ in range(4):
            await court_engine.cb_court_action(_make_cb(1001, f"court:bet:{trial.trial_id}:guilty"), board_id="b")
        assert trial.bet_counts[1001] == 1
        assert await get_user_global_balance(db, 1001) == 1750.0

        with patch("post_processor.process_new_post", AsyncMock(return_value=1)), \
             patch("summarize.summarize_text_with_hf", AsyncMock(return_value="")), \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(None, None))):
            summary = await court_engine.resolve_court_trial(trial.trial_id, bots=cb_q.bot)
        assert summary["outcome"] == "mistrial_quorum"
        assert await get_user_global_balance(db, 1001) == 2000.0


@pytest.mark.asyncio
async def test_2_court_quick_min_posts_30m_push_and_thread_mute_preserved(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 500.0, posts_count=1)  # newcomer blocked
    await _seed_user(db, 1002, 500.0, posts_count=5)  # valid initiator
    await _seed_user(db, 2002, 500.0, posts_count=10)
    await _seed_user(db, 3001, 500.0, posts_count=10)  # active 5m ago
    await _seed_user(db, 3002, 500.0, posts_count=10)  # isolated active 2m ago (MUST skip!)
    await _seed_user(db, 3002, 500.0, board_id="b", is_isolated=1, posts_count=10)
    await _seed_user(db, 3003, 500.0, posts_count=10)  # old 2d ago

    now = time.time()
    await _seed_post(db, 700, 2002, ts=now - 60)
    await _seed_post(db, 701, 3001, ts=now - 300)
    await _seed_post(db, 702, 3002, ts=now - 120)
    await _seed_post(db, 703, 3003, ts=now - 172800)

    # Seed an existing thread-scoped mute for defendant
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) "
            "VALUES (?, 'b', 'mute', 'thr_99', ?, 'thread_only')",
            (2002, now + 7200),
        )

    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        cb_new = _make_cb(1001, "court:quick:700")
        await court_engine.cb_court_quick(cb_new, board_id="b")
        assert not court_engine._active_trials
        assert "минимум 3" in cb_new.answer.call_args.args[0]

        cb_ok = _make_cb(1002, "court:quick:700")
        await court_engine.cb_court_quick(cb_ok, board_id="b")
        trial = next(iter(court_engine._active_trials.values()))
        assert "Анон [" in court_engine._format_trial_card(trial)

    pushed_uids = []
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(side_effect=lambda chat_id, **kw: (pushed_uids.append(chat_id), SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=999))[1])
    fake_bd = {"b": {"users": {"active": {1002, 2002, 3001, 3002, 3003}, "banned": set()}}}
    with patch("shared_state.board_data", fake_bd), \
         patch("court_engine.COURT_PUSH_DELAY_SEC", 0.0):
        await court_engine._broadcast_trial_card(fake_bot, trial, exclude_uid=1002)
    assert pushed_uids[0] == 3001
    assert 3002 not in pushed_uids  # isolated excluded!
    assert 2002 not in pushed_uids

    # Apply guilty mute and ensure thread_id='thr_99' row is NOT deleted
    with patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=False)):
        muted = await court_engine._apply_court_mute(db, 2002, "b", duration_sec=600)
    assert muted is True
    async with db.execute("SELECT thread_id FROM Mutes WHERE user_id = ? AND board_id = 'b'", (2002,)) as cur:
        threads = [r[0] for r in await cur.fetchall()]
    assert "thr_99" in threads
    assert None in threads


@pytest.mark.asyncio
async def test_3_bet_custom_oracle_blocks_creator_and_bettors_and_spontaneous_ai(isolated_test_db):
    db = isolated_test_db
    for uid in (1001, 1002, 1003, 1004, 1005):
        await _seed_user(db, uid, 1000.0)

    t0 = time.time() - 310.0
    m = bet_engine.BetMarket(
        market_id="orcguard",
        board_id="b",
        market_type="custom",
        creator_id=1001,
        question="Будет ли срач?",
        option_a="Да",
        option_b="Нет",
        created_at=t0,
        bet_close_at=t0 + 300.0,
        expires_at=t0 + 420.0,
        phase="voting",
        bet_sides={1002: "a", 1003: "b"},
        bet_amounts={1002: 200, 1003: 200},
    )
    bet_engine._active_markets[m.market_id] = m
    bet_engine._board_active_market["b"] = m.market_id

    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        cb_creator = _make_cb(1001, "bet:vote:orcguard:a")
        await bet_engine.cb_bet_vote(cb_creator, board_id="b")
        assert 1001 not in m.oracle_votes
        assert "Создатель" in cb_creator.answer.call_args.args[0]

        cb_bettor = _make_cb(1002, "bet:vote:orcguard:a")
        await bet_engine.cb_bet_vote(cb_bettor, board_id="b")
        assert 1002 not in m.oracle_votes
        assert "ставками" in cb_bettor.answer.call_args.args[0]

        cb_ok = _make_cb(1004, "bet:vote:orcguard:a")
        await bet_engine.cb_bet_vote(cb_ok, board_id="b")
        assert m.oracle_votes[1004] == "a"

    # Forced user-summoned AI post (no is_sage) MUST NOT trigger ai_roast
    await _seed_post(
        db, 801, 0,
        content={"type": "text", "text": "manual call", "is_ai": True, "persona_id": "cyberchad", "is_sage": False},
        ts=t0 + 320.0,
    )
    assert await bet_engine._find_ai_post_in_window(db, "b", t0 + 300.0, t0 + 400.0) is None
    await _seed_post(
        db, 802, 0,
        content={"type": "text", "text": "spontaneous!", "is_ai": True, "persona_id": "waifu", "is_sage": True},
        ts=t0 + 330.0,
    )
    assert await bet_engine._find_ai_post_in_window(db, "b", t0 + 300.0, t0 + 400.0) == 802

    # Peak auto-seeder opens 1 market only when >= 25 human posts exist in 30m
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    now = time.time()
    for i in range(26):
        await _seed_post(db, 900 + i, 5000 + (i % 4), ts=now - 60)
    with patch("post_processor.process_new_post", AsyncMock(return_value=1)), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        seeded = await bet_engine.maybe_autoseed_peak_bet_market(MagicMock(), board_id="b", now_ts=now)
    assert seeded is not None
    assert seeded.market_type == "even_odd"
    hub_text = bet_engine._format_hub_text("b", None)
    assert "Чёт/Нечёт" in bet_engine._build_hub_keyboard(None).inline_keyboard[0][0].text
    assert isinstance(hub_text, str)


@pytest.mark.asyncio
async def test_4_battle_filter_commands_videonote_caption_and_stt_timeout(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 500.0)
    await _seed_user(db, 2002, 500.0)

    battle = battle_engine.BattleDuel(
        battle_id="flt00001",
        board_id="sex",
        post_num=55,
        challenger_id=1001,
        opponent_id=2002,
        stake=250,
        excerpt="спорный пост",
        created_at=time.time(),
        accept_expires_at=time.time() + 180,
        submit_expires_at=time.time() + 90,
        status="active",
        challenger_paid=250,
        opponent_paid=250,
        prompt_message_ids={(1001, 9101), (2002, 9102)},
        challenger_label="Анон [Чапаев1]",
        opponent_label="Анон [Матрос2]",
    )
    battle_engine._active_battles[battle.battle_id] = battle
    battle_engine._board_active_battle["sex"] = battle.battle_id
    battle_engine._user_active_battle[1001] = battle.battle_id
    battle_engine._user_active_battle[2002] = battle.battle_id

    flt = battle_engine.IsActiveBattleReplyFilter()

    def _msg(uid: int, text=None, caption=None, voice=None, video_note=None, audio=None):
        m = MagicMock()
        m.from_user = SimpleNamespace(id=uid)
        m.reply_to_message = SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=9101 if uid == 1001 else 9102)
        m.text = text
        m.caption = caption
        m.voice = voice
        m.video_note = video_note
        m.audio = audio
        m.bot = MagicMock()
        m.bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="voice/a.ogg"))
        m.bot.download_file = AsyncMock(return_value=SimpleNamespace(read=lambda: b"OggS" + b"\x00" * 64))
        m.reply = AsyncMock()
        return m

    # Commands must NOT be swallowed by battle reply filter!
    assert await flt(_msg(1001, text="/help")) is False
    assert await flt(_msg(1001, caption="/menu")) is False

    # video_note and caption MUST be captured (so private battle lines never leak to /b/)
    vn_msg = _msg(1001, video_note=SimpleNamespace(file_id="vn1"))
    assert await flt(vn_msg) is True
    await battle_engine.handle_active_battle_reply(vn_msg)
    vn_msg.reply.assert_awaited_once()
    assert battle.challenger_line is None  # prompted to send voice/text

    cap_msg = _msg(1001, caption="панч в подписи")
    assert await flt(cap_msg) is True
    await battle_engine.handle_active_battle_reply(cap_msg)
    assert battle.challenger_line == "панч в подписи"

    # STT wall-clock timeout caps retries fast
    async def _slow_post(*args, **kwargs):
        await asyncio.sleep(5.0)

    fake_client = MagicMock()
    fake_client.post = AsyncMock(side_effect=_slow_post)
    fake_pool = MagicMock()
    fake_pool.get_all_active_tokens.return_value = ["k1", "k2", "k3"]
    voice_msg = _msg(2002, voice=SimpleNamespace(file_id="vf1", duration=5, file_size=512))
    t_start = time.monotonic()
    with patch("battle_engine.BATTLE_STT_WALL_CLOCK_SEC", 0.6), \
         patch("battle_engine.BATTLE_STT_TIMEOUT_SEC", 0.4), \
         patch("common.token_pool.groq_pool", fake_pool), \
         patch("summarize.get_shared_http_client", return_value=fake_client):
        transcript = await battle_engine._transcribe_voice_for_battle(voice_msg.bot, voice_msg)
    assert transcript == battle_engine.BATTLE_VOICE_FALLBACK_MARKER
    assert (time.monotonic() - t_start) < 2.0

    # Dynamic board header on result card (NOT hardcoded /b/)
    card_html = battle_engine._format_result_card(battle, {
        "outcome": "challenger", "judge_id": "cyberchad", "total_pot": 500, "payout": 450, "abu_burn": 50,
    })
    assert "/sex/" in card_html
    assert "БАТТЛ /b/" not in card_html
    assert "Анон [Чапаев1]" in card_html


@pytest.mark.asyncio
async def test_5_isolation_privacy_court_defendant_and_no_push_leaks(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 500.0, posts_count=10)
    await _seed_user(db, 2002, 500.0, is_isolated=1, posts_count=10)
    await _seed_post(db, 888, 2002, content={"type": "text", "text": "isolated post"})

    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))):
        cb_q = _make_cb(1001, "court:quick:888")
        await court_engine.cb_court_quick(cb_q, board_id="b")
        assert not court_engine._active_trials
        err = cb_q.answer.call_args.args[0].lower()
        assert "недоступен" in err
        assert "самоизоляц" not in err

    # Bet market push excludes isolated users
    market = bet_engine.BetMarket(
        market_id="iso_push",
        board_id="b",
        market_type="even_odd",
        creator_id=0,
        question="test?",
        option_a="Чёт",
        option_b="Нечёт",
        created_at=time.time(),
        bet_close_at=time.time() + 180,
        expires_at=time.time() + 600,
    )
    bet_engine._active_markets[market.market_id] = market
    await _seed_post(db, 889, 1001, ts=time.time() - 60)
    await _seed_post(db, 890, 2002, ts=time.time() - 30)
    sent_to = []
    fake_bot = MagicMock()
    fake_bot.send_message = AsyncMock(side_effect=lambda chat_id, **kw: (sent_to.append(chat_id), SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=1))[1])
    with patch("shared_state.board_data", {"b": {"users": {"active": {1001, 2002}, "banned": set()}}}), \
         patch("bet_engine.BET_PUSH_DELAY_SEC", 0.0):
        await bet_engine._broadcast_market_card(fake_bot, market, exclude_uid=0)
    assert 1001 in sent_to
    assert 2002 not in sent_to


@pytest.mark.asyncio
async def test_6_crash_restart_reconcile_escrows_refunds_all_three_engines(isolated_test_db):
    db = isolated_test_db
    for uid in (1001, 1002, 1003):
        await _seed_user(db, uid, 100.0)

    # Simulate crashed process left persisted rows in ChaosEscrowState while RAM dicts are empty
    await court_engine.ensure_escrow_tables(db)
    now = time.time()
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO ChaosEscrowState (engine, item_id, board_id, payload_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("court", "c_crash1", "b", json.dumps({"board_id": "b", "bets": {"1001": 250}}), now, now),
        )
        await db.execute(
            "INSERT INTO ChaosEscrowState (engine, item_id, board_id, payload_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("bet", "m_crash1", "b", json.dumps({"board_id": "b", "stakes": {"1002": 500}}), now, now),
        )
        await db.execute(
            "INSERT INTO ChaosEscrowState (engine, item_id, board_id, payload_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("battle", "b_crash1", "b", json.dumps({"board_id": "b", "stakes": {"1003": 300}}), now, now),
        )

    assert await court_engine.reconcile_stale_escrows(db) == 1
    assert await bet_engine.reconcile_stale_escrows(db) == 1
    assert await battle_engine.reconcile_stale_escrows(db) == 1
    # Calling twice is strictly idempotent (0 double refunds!)
    assert await court_engine.reconcile_stale_escrows(db) == 0
    assert await bet_engine.reconcile_stale_escrows(db) == 0
    assert await battle_engine.reconcile_stale_escrows(db) == 0

    assert await get_user_global_balance(db, 1001) == 350.0
    assert await get_user_global_balance(db, 1002) == 600.0
    assert await get_user_global_balance(db, 1003) == 400.0


@pytest.mark.asyncio
async def test_7_court_collusion_age_admin_defendant_cd_and_quick_race(isolated_test_db):
    db = isolated_test_db
    for uid in (1001, 1002, 2002, 424242):
        await _seed_user(db, uid, 1000.0, posts_count=10)
    now = time.time()
    # Post older than 24h must be rejected
    await _seed_post(db, 1500, 2002, ts=now - 90000.0)
    # Fresh post for race & defendant cooldown
    await _seed_post(db, 1501, 2002, ts=now - 60.0)
    # Admin post
    await _seed_post(db, 1502, 424242, ts=now - 60.0)

    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        cb_old = _make_cb(1001, "court:quick:1500")
        await court_engine.cb_court_quick(cb_old, board_id="b")
        assert not court_engine._active_trials
        assert "24 часов" in cb_old.answer.call_args.args[0]

        # Wave 14: admins are no longer immune to court (prevents easy admin fingerprinting)
        with patch("common.config.ADMIN_IDS", {424242}):
            cb_adm = _make_cb(1001, "court:quick:1502")
            await court_engine.cb_court_quick(cb_adm, board_id="b")
            assert len(court_engine._active_trials) == 1
        court_engine._active_trials.clear()
        court_engine._board_active_trial.clear()
        court_engine._user_court_cooldowns.clear()
        court_engine._defendant_court_cooldowns.clear()

        # Concurrent click by two friends on same fresh post opens strictly 1 trial
        cb_a = _make_cb(1001, "court:quick:1501")
        cb_b = _make_cb(1002, "court:quick:1501")
        await asyncio.gather(
            court_engine.cb_court_quick(cb_a, board_id="b"),
            court_engine.cb_court_quick(cb_b, board_id="b"),
        )
        assert len(court_engine._active_trials) == 1

        # After board trial closes, friend #2 cannot immediately re-sue same victim (60m defendant CD)
        court_engine._active_trials.clear()
        court_engine._board_active_trial.clear()
        cb_re = _make_cb(1002, "court:quick:1501")
        await court_engine.cb_court_quick(cb_re, board_id="b")
        assert not court_engine._active_trials
        assert "недавно уже подавали" in cb_re.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_8_bet_autoseed_slot_persists_in_global_stats_and_card_rule(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    for i in range(26):
        await _seed_post(db, 2000 + i, 5000 + (i % 4), ts=now - 60.0)
    with patch("post_processor.process_new_post", AsyncMock(return_value=1)), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        m1 = await bet_engine.maybe_autoseed_peak_bet_market(MagicMock(), board_id="b", now_ts=now, slot_key="2027-01-02:15:00")
        assert m1 is not None
        assert "полный возврат" in bet_engine._format_market_card(m1)
        # Simulate restart inside the same minute (empty RAM, market gone) -> GlobalStats blocks duplicate!
        bet_engine._active_markets.clear()
        bet_engine._board_active_market.clear()
        m2 = await bet_engine.maybe_autoseed_peak_bet_market(MagicMock(), board_id="b", now_ts=now, slot_key="2027-01-02:15:00")
        assert m2 is None


@pytest.mark.asyncio
async def test_9_battle_quick_edge_cases_double_tap_poor_ai_self_muted(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 200.0)  # poor for 500
    await _seed_user(db, 2002, 1000.0)  # valid opponent
    await _seed_user(db, 3003, 1000.0)  # muted opponent
    now = time.time()
    await _seed_post(db, 3001, 0, content={"type": "text", "text": "ai post", "is_ai": True}, ts=now - 30)
    await _seed_post(db, 3002, 1001, content={"type": "text", "text": "self post"}, ts=now - 30)
    await _seed_post(db, 3003, 3003, content={"type": "text", "text": "muted post"}, ts=now - 30)
    await _seed_post(db, 3004, 2002, content={"type": "text", "text": "ok post"}, ts=now - 30)

    async def _mute_check(_db, uid, _bid):
        return (uid == 3003, False)

    with patch("battle_engine._check_mute_state", side_effect=_mute_check), \
         patch("battle_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # Insufficient balance (200 < 500)
        cb_poor = _make_cb(1001, "battle:quick:3004:500")
        await battle_engine.cb_battle_quick(cb_poor, board_id="b")
        assert "Недостаточно" in cb_poor.answer.call_args.args[0]
        assert await get_user_global_balance(db, 1001) == 200.0

        # AI author & self post
        cb_ai = _make_cb(1001, "battle:quick:3001:0")
        await battle_engine.cb_battle_quick(cb_ai, board_id="b")
        assert "ИИ или системные" in cb_ai.answer.call_args.args[0]

        cb_self = _make_cb(1001, "battle:quick:3002:0")
        await battle_engine.cb_battle_quick(cb_self, board_id="b")
        assert "самого себя" in cb_self.answer.call_args.args[0]

        # Muted opponent rejected cleanly
        cb_muted = _make_cb(1001, "battle:quick:3003:0")
        await battle_engine.cb_battle_quick(cb_muted, board_id="b")
        assert "в муте" in cb_muted.answer.call_args.args[0]

        # Double-tap on mobile opens strictly 1 duel and deducts 500 ONCE
        await _seed_user(db, 1001, 1000.0)
        cb_t1 = _make_cb(1001, "battle:quick:3004:500")
        cb_t2 = _make_cb(1001, "battle:quick:3004:500")
        await asyncio.gather(
            battle_engine.cb_battle_quick(cb_t1, board_id="b"),
            battle_engine.cb_battle_quick(cb_t2, board_id="b"),
        )
        assert len(battle_engine._active_battles) == 1
        assert await get_user_global_balance(db, 1001) == 500.0

