# -*- coding: utf-8 -*-
"""Comprehensive unit tests for court_engine.py using isolated_test_db."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import court_engine
from common.database import get_abu_fund_total, get_user_global_balance
from common.db_pool import db_transaction


@pytest.fixture(autouse=True)
def _reset_court_state():
    court_engine._active_trials.clear()
    court_engine._board_active_trial.clear()
    court_engine._user_court_cooldowns.clear()
    court_engine._defendant_court_cooldowns.clear()
    yield
    for trial in list(court_engine._active_trials.values()):
        if trial.timer_task and not trial.timer_task.done():
            trial.timer_task.cancel()
    court_engine._active_trials.clear()
    court_engine._board_active_trial.clear()
    court_engine._user_court_cooldowns.clear()
    court_engine._defendant_court_cooldowns.clear()


def _make_message(
    user_id: int,
    *,
    reply_mid: int | None = 500,
    reply_text: str = "пост подозреваемого",
    chat_id: int | None = None,
    bot_id: int = 999000,
) -> MagicMock:
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=user_id, is_bot=False, username=f"real_{user_id}", full_name=f"Real Name {user_id}")
    msg.chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id, type="private")
    msg.text = "/court"
    msg.caption = None
    msg.bot = MagicMock()
    msg.bot.id = bot_id
    msg.bot.send_message = AsyncMock()
    msg.bot.edit_message_text = AsyncMock()
    msg.reply = AsyncMock()
    sent_card = SimpleNamespace(chat=SimpleNamespace(id=msg.chat.id), message_id=7771)
    msg.answer = AsyncMock(return_value=sent_card)
    if reply_mid is not None:
        msg.reply_to_message = SimpleNamespace(
            chat=SimpleNamespace(id=msg.chat.id),
            message_id=reply_mid,
            text=reply_text,
            caption=None,
        )
    else:
        msg.reply_to_message = None
    return msg


def _make_callback(user_id: int, data: str, chat_id: int | None = None, msg_id: int = 7771) -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, is_bot=False, username=f"real_{user_id}")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.edit_message_text = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id)
    cb.message.message_id = msg_id
    cb.message.edit_text = AsyncMock()
    return cb


async def _seed_user(db, user_id: int, balance: float = 0.0, board_id: str = "b", is_isolated: int = 0, posts_count: int = 5) -> None:
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, is_isolated, posts_count) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, board_id) DO UPDATE SET balance = ?, is_isolated = ?, posts_count = ?",
            (user_id, board_id, balance, is_isolated, posts_count, balance, is_isolated, posts_count),
        )


def _create_trial_direct(
    *,
    trial_id: str = "abcd1234",
    board_id: str = "b",
    post_num: int = 42,
    defendant_id: int = 2002,
    initiator_id: int = 1001,
    excerpt: str = "спорный пост",
) -> court_engine.CourtTrial:
    now = time.time()
    trial = court_engine.CourtTrial(
        trial_id=trial_id,
        board_id=board_id,
        post_num=post_num,
        defendant_id=defendant_id,
        initiator_id=initiator_id,
        excerpt=excerpt,
        created_at=now,
        expires_at=now + court_engine.COURT_DURATION_SEC,
        cards=[(initiator_id, 7771)],
    )
    court_engine._active_trials[trial_id] = trial
    court_engine._board_active_trial[board_id] = trial_id
    return trial


@pytest.mark.asyncio
async def test_cmd_court_rejects_non_reply_self_ai_and_cooldown(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 500)
    await _seed_user(db, 2002, 500)
    await _seed_user(db, 3003, 500)

    mute_patch = patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False)))
    spawn_patch = patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close())

    with mute_patch, spawn_patch:
        # Non-reply
        m_no_reply = _make_message(1001, reply_mid=None)
        await court_engine.cmd_court(m_no_reply, board_id="b")
        m_no_reply.reply.assert_awaited_once()
        assert not court_engine._active_trials

        # Self-court
        with patch("court_engine._resolve_reply_target", AsyncMock(return_value=(10, 1001, {"content": "my post"}))):
            m_self = _make_message(1001)
            await court_engine.cmd_court(m_self, board_id="b")
            assert "самого себя" in m_self.reply.call_args.args[0]
            assert not court_engine._active_trials

        # AI author
        with patch("court_engine._resolve_reply_target", AsyncMock(return_value=(11, 777, {"content": "ai post"}))):
            m_ai = _make_message(1001)
            await court_engine.cmd_court(m_ai, board_id="b")
            assert "не подсудны" in m_ai.reply.call_args.args[0]
            assert not court_engine._active_trials

        # Valid trial starts with anonymous labels (no real TG username/ID)
        with patch("court_engine._resolve_reply_target", AsyncMock(return_value=(12, 2002, {"content": "hello world"}))):
            m_ok = _make_message(1001)
            await court_engine.cmd_court(m_ok, board_id="b")
            assert len(court_engine._active_trials) == 1
            card_sent = m_ok.answer.call_args.args[0]
            assert "Анон [" in card_sent
            assert "#12" in card_sent
            assert "2002" not in card_sent
            assert "real_2002" not in card_sent

            # Second trial on same board rejected
            m_dup = _make_message(3003)
            await court_engine.cmd_court(m_dup, board_id="b")
            assert "уже идёт заседание" in m_dup.reply.call_args.args[0]

        # Clear active board trial, caller still on 10-min cooldown
        court_engine._active_trials.clear()
        court_engine._board_active_trial.clear()
        with patch("court_engine._resolve_reply_target", AsyncMock(return_value=(13, 2002, {"content": "again"}))):
            m_cd = _make_message(1001)
            await court_engine.cmd_court(m_cd, board_id="b")
            assert "Кулдаун" in m_cd.reply.call_args.args[0]


@pytest.mark.asyncio
async def test_vote_and_bet_rules_locks_and_atomicity(isolated_test_db):
    db = isolated_test_db
    for uid, bal in ((2002, 500), (3001, 2000), (3002, 100), (3003, 1500)):
        await _seed_user(db, uid, bal)

    trial = _create_trial_direct()

    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # Defendant cannot vote or bet
        cb_def = _make_callback(2002, f"court:vote:{trial.trial_id}:innocent")
        await court_engine.cb_court_action(cb_def, board_id="b")
        assert 2002 not in trial.votes

        # Voter votes guilty, cannot change or bet opposite side
        cb_v1 = _make_callback(3001, f"court:vote:{trial.trial_id}:guilty")
        await court_engine.cb_court_action(cb_v1, board_id="b")
        assert trial.votes[3001] == "guilty"

        cb_v1_change = _make_callback(3001, f"court:vote:{trial.trial_id}:innocent")
        await court_engine.cb_court_action(cb_v1_change, board_id="b")
        assert trial.votes[3001] == "guilty"

        cb_v1_opp = _make_callback(3001, f"court:bet:{trial.trial_id}:innocent")
        await court_engine.cb_court_action(cb_v1_opp, board_id="b")
        assert 3001 not in trial.bet_counts

        # Betting allowed up to 4 times (1000 ₪ max) on same side
        for expected_cnt in range(1, 5):
            cb_b = _make_callback(3001, f"court:bet:{trial.trial_id}:guilty")
            await court_engine.cb_court_action(cb_b, board_id="b")
            assert trial.bet_counts[3001] == expected_cnt
        cb_b_5 = _make_callback(3001, f"court:bet:{trial.trial_id}:guilty")
        await court_engine.cb_court_action(cb_b_5, board_id="b")
        assert trial.bet_counts[3001] == 4
        assert await get_user_global_balance(db, 3001) == 1000.0

        # Insufficient balance rejected cleanly
        cb_poor = _make_callback(3002, f"court:bet:{trial.trial_id}:innocent")
        await court_engine.cb_court_action(cb_poor, board_id="b")
        assert 3002 not in trial.bet_counts
        assert await get_user_global_balance(db, 3002) == 100.0

        # Free vote + bet from same user counts ONCE toward quorum/tally
        assert trial.total_votes == 1

        # Verify ledger category recorded
        async with db.execute(
            "SELECT COUNT(*), SUM(amount) FROM UserTransactions WHERE user_id = ? AND category = 'court_bet'",
            (3001,),
        ) as cur:
            cnt, total = await cur.fetchone()
        assert cnt == 4
        assert total == -1000.0


@pytest.mark.asyncio
async def test_resolve_guilty_payout_burn_mute_and_idempotency(isolated_test_db):
    db = isolated_test_db
    for uid, bal in ((2002, 500), (3001, 1000), (3002, 1000), (3003, 1000), (3004, 1000)):
        await _seed_user(db, uid, bal)

    trial = _create_trial_direct(trial_id="guilty01")
    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # 3001: bet 2x guilty (500), 3002: bet 1x guilty (250), 3003: bet 1x innocent (250), 3004: free guilty
        await court_engine.cb_court_action(_make_callback(3001, "court:bet:guilty01:guilty"), board_id="b")
        await court_engine.cb_court_action(_make_callback(3001, "court:bet:guilty01:guilty"), board_id="b")
        await court_engine.cb_court_action(_make_callback(3002, "court:bet:guilty01:guilty"), board_id="b")
        await court_engine.cb_court_action(_make_callback(3003, "court:bet:guilty01:innocent"), board_id="b")
        await court_engine.cb_court_action(_make_callback(3004, "court:vote:guilty01:guilty"), board_id="b")

    # Total pot = 1000, burn = 150, distributable = 850.
    # 3001 share = (500*850)//750 = 566, 3002 share = (250*850)//750 = 283, remainder = 1 -> abu_burn = 151.
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    posts_sent = []

    async def _fake_post(params):
        posts_sent.append(params)
        return 900 + len(posts_sent)

    with patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=False)), \
         patch("post_processor.process_new_post", side_effect=_fake_post), \
         patch("summarize.summarize_text_with_hf", AsyncMock(return_value="Виновен. Десять минут тишины.")), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"OGG_DATA", None))) as mock_tts:
        summary = await court_engine.resolve_court_trial("guilty01", bots=bot)
        second_call = await court_engine.resolve_court_trial("guilty01", bots=bot)

    assert second_call is None
    assert summary is not None
    assert summary["outcome"] == "guilty"
    assert summary["muted"] is True
    assert summary["amulet_deflected"] is False
    assert summary["abu_burn"] == 151
    assert await get_user_global_balance(db, 3001) == 500 + 566
    assert await get_user_global_balance(db, 3002) == 750 + 283
    assert await get_user_global_balance(db, 3003) == 750
    assert await get_abu_fund_total(db) == 151

    # Mute persisted for ~10 minutes
    async with db.execute(
        "SELECT expires_at FROM Mutes WHERE user_id = ? AND board_id = 'b' AND mute_type = 'mute'",
        (2002,),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None and 540 <= (float(row[0]) - time.time()) <= 610

    # Both result card and voice verdict posted anonymously as interrogator
    assert len(posts_sent) == 2
    assert posts_sent[0].user_id == 0
    assert posts_sent[0].content["persona_id"] == "interrogator"
    assert posts_sent[0].content["is_system_message"] is True
    assert posts_sent[0].content["is_ai"] is True
    assert posts_sent[1].content["type"] == "voice"
    assert posts_sent[1].content["voice_bytes"] == b"OGG_DATA"
    mock_tts.assert_awaited_once()
    assert mock_tts.call_args.kwargs["persona_id"] == "interrogator"
    assert mock_tts.call_args.kwargs["allow_female_fallback"] is False


@pytest.mark.asyncio
async def test_guilty_deflected_by_amulet_and_tts_failure_safe(isolated_test_db):
    db = isolated_test_db
    for uid in (2002, 3001, 3002, 3003):
        await _seed_user(db, uid, 500)

    trial = _create_trial_direct(trial_id="amulet01")
    trial.votes = {3001: "guilty", 3002: "guilty", 3003: "innocent"}

    posts_sent = []

    async def _fake_post(params):
        posts_sent.append(params)
        return 910

    with patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=True)), \
         patch("post_processor.process_new_post", side_effect=_fake_post), \
         patch("summarize.summarize_text_with_hf", AsyncMock(side_effect=RuntimeError("LLM down"))), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(side_effect=RuntimeError("TTS down"))):
        summary = await court_engine.resolve_court_trial("amulet01", bots=MagicMock(edit_message_text=AsyncMock()))

    assert summary is not None
    assert summary["outcome"] == "guilty"
    assert summary["amulet_deflected"] is True
    assert summary["muted"] is False
    async with db.execute("SELECT COUNT(*) FROM Mutes WHERE user_id = ?", (2002,)) as cur:
        assert (await cur.fetchone())[0] == 0
    # Card still posted even when LLM and TTS fail
    assert len(posts_sent) == 1
    assert "Оберег" in posts_sent[0].content["text"]


@pytest.mark.asyncio
async def test_refund_on_no_quorum_tie_no_winners_and_shutdown(isolated_test_db):
    db = isolated_test_db
    for uid in (3001, 3002, 3003, 3004):
        await _seed_user(db, uid, 1000)

    bot = MagicMock(edit_message_text=AsyncMock())
    post_patch = patch("post_processor.process_new_post", AsyncMock(return_value=1))
    tts_patch = patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(None, None)))
    llm_patch = patch("summarize.summarize_text_with_hf", AsyncMock(return_value=""))

    with post_patch, tts_patch, llm_patch, \
         patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # 1. No quorum (<3 votes)
        t1 = _create_trial_direct(trial_id="quorum01", board_id="b")
        await court_engine.cb_court_action(_make_callback(3001, "court:bet:quorum01:guilty"), board_id="b")
        s1 = await court_engine.resolve_court_trial("quorum01", bots=bot)
        assert s1["outcome"] == "mistrial_quorum"
        assert await get_user_global_balance(db, 3001) == 1000

        # 2. Tie (2 vs 2)
        t2 = _create_trial_direct(trial_id="tie00001", board_id="b")
        await court_engine.cb_court_action(_make_callback(3001, "court:bet:tie00001:guilty"), board_id="b")
        await court_engine.cb_court_action(_make_callback(3002, "court:bet:tie00001:innocent"), board_id="b")
        t2.votes = {3003: "guilty", 3004: "innocent"}
        s2 = await court_engine.resolve_court_trial("tie00001", bots=bot)
        assert s2["outcome"] == "mistrial_tie"
        assert await get_user_global_balance(db, 3001) == 1000
        assert await get_user_global_balance(db, 3002) == 1000

        # 3. Winning side has NO bettors -> 100% refund, 0 burn
        t3 = _create_trial_direct(trial_id="nowin001", board_id="b")
        await court_engine.cb_court_action(_make_callback(3001, "court:bet:nowin001:guilty"), board_id="b")
        t3.votes = {3002: "innocent", 3003: "innocent"}
        s3 = await court_engine.resolve_court_trial("nowin001", bots=bot)
        assert s3["outcome"] == "innocent"
        assert s3["refund_reason"] == "no_winners"
        assert s3["abu_burn"] == 0
        assert await get_user_global_balance(db, 3001) == 1000

        # 4. Graceful shutdown refunds active unsettled bets and cancels timers
        t4 = _create_trial_direct(trial_id="shut0001", board_id="b")
        t4.timer_task = asyncio.create_task(asyncio.sleep(60))
        await court_engine.cb_court_action(_make_callback(3001, "court:bet:shut0001:guilty"), board_id="b")
        await court_engine.cb_court_action(_make_callback(3002, "court:bet:shut0001:innocent"), board_id="b")
        assert await get_user_global_balance(db, 3001) == 750
        assert await get_user_global_balance(db, 3002) == 750

        refunded_cnt = await court_engine.refund_all_active_court_bets()
        assert refunded_cnt == 2
        assert t4.timer_task is None
        assert not court_engine._active_trials
        assert await get_user_global_balance(db, 3001) == 1000
        assert await get_user_global_balance(db, 3002) == 1000
        assert await get_abu_fund_total(db) == 0.0
