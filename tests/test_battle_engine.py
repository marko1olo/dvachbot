# -*- coding: utf-8 -*-
"""Comprehensive async unit tests for battle_engine.py using isolated_test_db."""
from __future__ import annotations

import asyncio
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import battle_engine
from common.database import get_abu_fund_total, get_user_global_balance
from common.db_pool import db_transaction


@pytest.fixture(autouse=True)
def _reset_battle_state():
    battle_engine._active_battles.clear()
    battle_engine._board_active_battle.clear()
    battle_engine._user_active_battle.clear()
    battle_engine._user_battle_cooldowns.clear()
    yield
    for battle in list(battle_engine._active_battles.values()):
        if battle.timer_task and not battle.timer_task.done():
            battle.timer_task.cancel()
    battle_engine._active_battles.clear()
    battle_engine._board_active_battle.clear()
    battle_engine._user_active_battle.clear()
    battle_engine._user_battle_cooldowns.clear()


def _make_message(
    user_id: int,
    *,
    text: str | None = "/battle",
    reply_mid: int | None = 500,
    reply_chat_id: int | None = None,
    reply_text: str = "оригинальный пост анона",
    chat_id: int | None = None,
    bot_id: int = 999000,
    voice: SimpleNamespace | None = None,
) -> MagicMock:
    cid = chat_id if chat_id is not None else user_id
    msg = MagicMock()
    msg.from_user = SimpleNamespace(
        id=user_id,
        is_bot=False,
        username=f"real_{user_id}",
        full_name=f"Real Name {user_id}",
    )
    msg.chat = SimpleNamespace(id=cid, type="private")
    msg.text = text
    msg.caption = None
    msg.voice = voice
    msg.video_note = None
    msg.audio = None
    msg.bot = MagicMock()
    msg.bot.id = bot_id
    msg.bot.send_message = AsyncMock(side_effect=lambda chat_id, **kw: SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        message_id=8800 + (chat_id % 100),
    ))
    msg.bot.edit_message_text = AsyncMock()
    msg.bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="voice/test.ogg"))
    msg.bot.download_file = AsyncMock(return_value=io.BytesIO(b"OggS" + b"\x01" * 128))
    msg.reply = AsyncMock()
    sent_card = SimpleNamespace(chat=SimpleNamespace(id=cid), message_id=7701)
    msg.answer = AsyncMock(return_value=sent_card)
    if reply_mid is not None:
        msg.reply_to_message = SimpleNamespace(
            chat=SimpleNamespace(id=reply_chat_id if reply_chat_id is not None else cid),
            message_id=reply_mid,
            text=reply_text,
            caption=None,
        )
    else:
        msg.reply_to_message = None
    return msg


def _make_callback(user_id: int, data: str, chat_id: int | None = None, msg_id: int = 7701) -> MagicMock:
    cid = chat_id if chat_id is not None else user_id
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, is_bot=False, username=f"real_{user_id}")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock(side_effect=lambda chat_id, **kw: SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        message_id=9100 + (chat_id % 100),
    ))
    cb.bot.edit_message_text = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=cid)
    cb.message.message_id = msg_id
    cb.message.edit_text = AsyncMock()
    return cb


async def _seed_user(db, user_id: int, balance: float = 0.0, board_id: str = "b", is_isolated: int = 0) -> None:
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, board_id) DO UPDATE SET balance = ?, is_isolated = ?",
            (user_id, board_id, balance, is_isolated, balance, is_isolated),
        )


def _create_battle_direct(
    *,
    battle_id: str = "duel0001",
    board_id: str = "b",
    post_num: int = 42,
    challenger_id: int = 1001,
    opponent_id: int = 2002,
    stake: int = 250,
    status: str = "active",
    challenger_paid: int | None = None,
    opponent_paid: int | None = None,
    prompt_message_ids: set[tuple[int, int]] | None = None,
) -> battle_engine.BattleDuel:
    now = time.time()
    c_paid = stake if challenger_paid is None else challenger_paid
    o_paid = (stake if status == "active" else 0) if opponent_paid is None else opponent_paid
    battle = battle_engine.BattleDuel(
        battle_id=battle_id,
        board_id=board_id,
        post_num=post_num,
        challenger_id=challenger_id,
        opponent_id=opponent_id,
        stake=stake,
        excerpt="спорный пост про пиццу",
        created_at=now,
        accept_expires_at=now + battle_engine.BATTLE_ACCEPT_SEC,
        submit_expires_at=now + battle_engine.BATTLE_SUBMIT_SEC if status == "active" else 0.0,
        status=status,
        challenger_paid=c_paid,
        opponent_paid=o_paid,
        prompt_message_ids=set(prompt_message_ids or {(1001, 9101), (2002, 9102)}),
        cards=[(1001, 7701), (2002, 8802)],
    )
    battle_engine._active_battles[battle_id] = battle
    battle_engine._board_active_battle[board_id] = battle_id
    battle_engine._user_active_battle[challenger_id] = battle_id
    battle_engine._user_active_battle[opponent_id] = battle_id
    return battle


@pytest.mark.asyncio
async def test_cmd_battle_hub_and_validations(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 1000)
    await _seed_user(db, 2002, 1000)
    await _seed_user(db, 3003, 1000)
    await _seed_user(db, 4004, 1000, is_isolated=1)

    with patch("battle_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("battle_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # Non-reply shows hub
        m_hub = _make_message(1001, text="/battle", reply_mid=None)
        await battle_engine.cmd_battle(m_hub, board_id="b")
        m_hub.reply.assert_awaited_once()
        hub_text = m_hub.reply.call_args.args[0]
        assert "ГОЛОСОВОЙ БАТТЛ" in hub_text
        assert "Арена свободна" in hub_text
        assert not battle_engine._active_battles

        # Hub callback refreshes cleanly
        cb_hub = _make_callback(1001, "battle:hub")
        await battle_engine.cb_battle_hub(cb_hub, board_id="b")
        cb_hub.answer.assert_awaited_once()
        cb_hub.message.edit_text.assert_awaited_once()

        # Invalid stakes rejected
        for bad_cmd in ("/battle abc", "/battle 50", "/battle 5001", "/battle -10"):
            m_bad = _make_message(1001, text=bad_cmd)
            await battle_engine.cmd_battle(m_bad, board_id="b")
            assert "❌" in m_bad.reply.call_args.args[0]
        assert not battle_engine._active_battles

        # Self-battle forbidden
        with patch("battle_engine._resolve_reply_target", AsyncMock(return_value=(10, 1001, {"content": "my post"}))):
            m_self = _make_message(1001, text="/battle 200")
            await battle_engine.cmd_battle(m_self, board_id="b")
            assert "самого себя" in m_self.reply.call_args.args[0]

        # AI / mimicry / bot-authored posts forbidden
        for bad_uid, bad_post in (
            (777, {"content": "ai"}),
            (0, {"content": "sys"}),
            (999000, {"content": "bot"}),
            (5555, {"content": {"text": "fake", "is_ai": True}}),
        ):
            with patch("battle_engine._resolve_reply_target", AsyncMock(return_value=(11, bad_uid, bad_post))):
                m_ai = _make_message(1001, text="/battle 200")
                await battle_engine.cmd_battle(m_ai, board_id="b")
                assert "ИИ или системные" in m_ai.reply.call_args.args[0]

        # Isolated opponent forbidden (neutral copy, zero isolation leak!)
        with patch("battle_engine._resolve_reply_target", AsyncMock(return_value=(14, 4004, {"content": "hi"}))):
            m_iso = _make_message(1001, text="/battle 200")
            await battle_engine.cmd_battle(m_iso, board_id="b")
            iso_msg = m_iso.reply.call_args.args[0].lower()
            assert "недоступен" in iso_msg
            assert "самоизоляц" not in iso_msg

        # Insufficient balance releases reservation and does NOT charge cooldown
        with patch("battle_engine._resolve_reply_target", AsyncMock(return_value=(15, 2002, {"content": "fight"}))):
            m_poor = _make_message(1001, text="/battle 2000")
            await battle_engine.cmd_battle(m_poor, board_id="b")
            assert "Недостаточно" in m_poor.reply.call_args.args[0]
            assert not battle_engine._active_battles
            assert not battle_engine._user_active_battle
            assert 1001 not in battle_engine._user_battle_cooldowns

    # Public-muted caller rejected; shadow-muted caller gets stealth no-op
    with patch("battle_engine._check_mute_state", AsyncMock(return_value=(True, False))):
        m_pub = _make_message(1001, text="/battle 100")
        await battle_engine.cmd_battle(m_pub, board_id="b")
        assert "Замученным" in m_pub.reply.call_args.args[0]

    with patch("battle_engine._check_mute_state", AsyncMock(return_value=(False, True))):
        m_sh = _make_message(1001, text="/battle 100")
        await battle_engine.cmd_battle(m_sh, board_id="b")
        assert "зарегистрирован" in m_sh.reply.call_args.args[0]
        assert not battle_engine._active_battles
        assert await get_user_global_balance(db, 1001) == 1000.0


@pytest.mark.asyncio
async def test_challenge_accept_decline_cooldown_and_anonymity(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 1000)
    await _seed_user(db, 2002, 100)  # too poor to accept 300
    await _seed_user(db, 3003, 1000)

    with patch("battle_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("battle_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()), \
         patch("battle_engine._resolve_reply_target", AsyncMock(return_value=(42, 2002, {"content": "выходи раз на раз"}))):
        m_start = _make_message(1001, text="/battle 300")
        await battle_engine.cmd_battle(m_start, board_id="b")

        assert len(battle_engine._active_battles) == 1
        battle = next(iter(battle_engine._active_battles.values()))
        assert battle.stake == 300
        assert battle.challenger_paid == 300
        assert battle.status == "pending"
        assert await get_user_global_balance(db, 1001) == 700.0

        # Card + DM strictly anonymous (no user IDs or usernames)
        board_card = m_start.answer.call_args.args[0]
        dm_card = m_start.bot.send_message.call_args.kwargs["text"]
        for txt in (board_card, dm_card):
            assert "1001" not in txt
            assert "2002" not in txt
            assert "real_1001" not in txt
            assert "real_2002" not in txt

        # Third party cannot accept or decline; challenger cannot accept own duel
        await battle_engine.cb_battle_action(_make_callback(3003, f"battle:accept:{battle.battle_id}"), board_id="b")
        await battle_engine.cb_battle_action(_make_callback(1001, f"battle:accept:{battle.battle_id}"), board_id="b")
        await battle_engine.cb_battle_action(_make_callback(3003, f"battle:decline:{battle.battle_id}"), board_id="b")
        assert battle.status == "pending"

        # Second battle on same board blocked
        m_dup = _make_message(3003, text="/battle 100")
        await battle_engine.cmd_battle(m_dup, board_id="b")
        assert "уже идёт баттл" in m_dup.reply.call_args.args[0]

        # Opponent with insufficient balance cannot accept, duel stays pending
        cb_poor = _make_callback(2002, f"battle:accept:{battle.battle_id}")
        await battle_engine.cb_battle_action(cb_poor, board_id="b")
        assert "Недостаточно" in cb_poor.answer.call_args.args[0]
        assert battle.status == "pending"

        # Top up opponent and accept -> stake deducted atomically, prompt DMs stored
        await _seed_user(db, 2002, 500)
        cb_acc = _make_callback(2002, f"battle:accept:{battle.battle_id}")
        await battle_engine.cb_battle_action(cb_acc, board_id="b")
        assert battle.status == "active"
        assert battle.opponent_paid == 300
        assert await get_user_global_balance(db, 2002) == 200.0
        assert len(battle.prompt_message_ids) == 2

        # Ledger recorded both battle_bet entries
        async with db.execute(
            "SELECT COUNT(*), SUM(amount) FROM UserTransactions WHERE category = 'battle_bet'",
        ) as cur:
            cnt, total = await cur.fetchone()
        assert cnt == 2
        assert total == -600.0

        # Cannot decline once active
        cb_late_dec = _make_callback(1001, f"battle:decline:{battle.battle_id}")
        await battle_engine.cb_battle_action(cb_late_dec, board_id="b")
        assert battle.status == "active"

        # Pending decline refunds challenger 100%
        battle_engine._active_battles.clear()
        battle_engine._board_active_battle.clear()
        battle_engine._user_active_battle.clear()
        battle_engine._user_battle_cooldowns.clear()
        m_start2 = _make_message(1001, text="/battle 250")
        await battle_engine.cmd_battle(m_start2, board_id="b")
        b2 = next(iter(battle_engine._active_battles.values()))
        assert await get_user_global_balance(db, 1001) == 450.0
        await battle_engine.cb_battle_action(_make_callback(2002, f"battle:decline:{b2.battle_id}"), board_id="b")
        assert await get_user_global_balance(db, 1001) == 700.0
        assert not battle_engine._active_battles

        # Cooldown enforced for 5 minutes after valid duel start
        m_cd = _make_message(1001, text="/battle 250")
        await battle_engine.cmd_battle(m_cd, board_id="b")
        assert "Кулдаун" in m_cd.reply.call_args.args[0]


@pytest.mark.asyncio
async def test_reply_filter_voice_stt_and_battle_say_resolution(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 500)
    await _seed_user(db, 2002, 500)

    battle = _create_battle_direct(
        battle_id="full0001",
        stake=500,
        prompt_message_ids={(1001, 9101), (2002, 9102)},
    )
    flt = battle_engine.IsActiveBattleReplyFilter()

    # Non-matching replies must NOT be captured
    assert await flt(_make_message(1001, text="обычный пост", reply_mid=999)) is False
    assert await flt(_make_message(3003, text="чужак", reply_mid=9101, reply_chat_id=1001)) is False
    assert await flt(_make_message(1001, text="   ", reply_mid=9101)) is False
    assert await flt(_make_message(1001, text=None, voice=None, reply_mid=9101)) is False

    # Valid voice reply matches filter
    voice_obj = SimpleNamespace(file_id="vf_123", duration=6, file_size=2048)
    m_voice = _make_message(1001, text=None, voice=voice_obj, reply_mid=9101)
    assert await flt(m_voice) is True

    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {"text": "твой рэп звучит как диалап в подвале"}
    fake_client = MagicMock()
    fake_client.post = AsyncMock(return_value=fake_resp)
    fake_pool = MagicMock()
    fake_pool.get_all_active_tokens.return_value = ["gsk_fake_test_key"]

    with patch("common.token_pool.groq_pool", fake_pool), \
         patch("summarize.get_shared_http_client", return_value=fake_client):
        await battle_engine.handle_active_battle_reply(m_voice)

    assert battle.challenger_line == "твой рэп звучит как диалап в подвале"
    assert battle.challenger_input_type == "voice"
    # Second reply by same user no longer matches filter
    assert await flt(_make_message(1001, text="второй панч", reply_mid=9101)) is False

    # Opponent submits via /battle_say -> triggers immediate AI judge resolution!
    posts_sent = []

    async def _fake_post(params):
        posts_sent.append(params)
        return 500 + len(posts_sent)

    m_opp = _make_message(2002, text="/battle_say у тебя даже модем рыдает от стыда", reply_mid=None)
    llm_json = json.dumps({
        "winner": "opponent",
        "verdict": "Анон №2 размазал соперника одной строкой. Анон №1 идёт чинить модем и плакать.",
    }, ensure_ascii=False)

    with patch("post_processor.process_new_post", side_effect=_fake_post), \
         patch("battle_engine.secrets.randbelow", return_value=0), \
         patch("summarize.summarize_text_with_hf", AsyncMock(return_value=llm_json)), \
         patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=True)), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(return_value=(b"OGG_VERDICT", None))) as mock_tts:
        await battle_engine.cmd_battle_say(m_opp)
        # Idempotency check
        assert await battle_engine.resolve_battle("full0001", bots=m_opp.bot) is None

    # Total pot = 1000, burn = 100 (10%), payout = 900. Amulet NEVER flips opponent's win!
    assert await get_user_global_balance(db, 2002) == 500 + 900
    assert await get_user_global_balance(db, 1001) == 500
    assert await get_abu_fund_total(db) == 100.0
    assert not battle_engine._active_battles
    assert not battle_engine._user_active_battle

    # Result card + voice posted anonymously with archive_allowed=True
    assert len(posts_sent) == 2
    card = posts_sent[0]
    voice_post = posts_sent[1]
    assert card.user_id == 0
    assert card.content["is_system_message"] is True
    assert card.content["is_ai"] is True
    assert card.content["archive_allowed"] is True
    assert card.content["persona_id"] in battle_engine.BATTLE_JUDGES
    assert "Оберег" in card.content["text"]  # flavor line only
    assert "1001" not in card.content["text"]
    assert "2002" not in card.content["text"]
    assert voice_post.content["type"] == "voice"
    assert voice_post.content["voice_bytes"] == b"OGG_VERDICT"
    assert voice_post.content["archive_allowed"] is True
    mock_tts.assert_awaited_once()
    assert mock_tts.call_args.kwargs["allow_female_fallback"] is False
    assert mock_tts.call_args.kwargs["max_tts_chars"] == 450


@pytest.mark.asyncio
async def test_forfeit_no_show_invalid_json_fallback_tts_failure_and_free_duel(isolated_test_db):
    db = isolated_test_db
    for uid in (1001, 2002):
        await _seed_user(db, uid, 500)

    bot = MagicMock(edit_message_text=AsyncMock())
    posts_sent = []

    async def _fake_post(params):
        posts_sent.append(params)
        return 1

    with patch("post_processor.process_new_post", side_effect=_fake_post), \
         patch("ai_manager.check_user_has_cyberchad_amulet", AsyncMock(return_value=False)), \
         patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", AsyncMock(side_effect=RuntimeError("TTS down"))):
        # 1. Both no-show -> 100% refund, 0 burn
        _create_battle_direct(battle_id="noshow01", stake=250)
        s1 = await battle_engine.resolve_battle("noshow01", bots=bot)
        assert s1["outcome"] == "no_submissions"
        assert await get_user_global_balance(db, 1001) == 750.0
        assert await get_user_global_balance(db, 2002) == 750.0
        assert await get_abu_fund_total(db) == 0.0

        # 2. Only challenger submits -> forfeit win minus 10% burn (pot 500 -> burn 50, payout 450)
        b2 = _create_battle_direct(battle_id="forfeit1", stake=250)
        b2.challenger_line = "соперник уснул в тарелке"
        s2 = await battle_engine.resolve_battle("forfeit1", bots=bot)
        assert s2["outcome"] == "challenger"
        assert s2["forfeit"] is True
        assert s2["payout"] == 450
        assert s2["abu_burn"] == 50
        assert await get_user_global_balance(db, 1001) == 1200.0
        assert await get_abu_fund_total(db) == 50.0

        # 3. Free friendly duel (0 ₪) + invalid JSON LLM response -> deterministic heuristic fallback
        b3 = _create_battle_direct(battle_id="free0001", stake=0, challenger_paid=0, opponent_paid=0)
        b3.challenger_line = "слабо"
        b3.opponent_line = "длинный разнообразный сочный разгромный панч без единого повтора слов"
        with patch("summarize.summarize_text_with_hf", AsyncMock(return_value="невалидный ответ без json")):
            s3 = await battle_engine.resolve_battle("free0001", bots=bot)
        assert s3["outcome"] == "opponent"
        assert s3["payout"] == 0
        assert s3["abu_burn"] == 0
        assert len(s3["verdict"]) >= 12
        assert await get_abu_fund_total(db) == 50.0

        # 4. STT failure fallback marker loses cleanly to real line under heuristic
        b4 = _create_battle_direct(battle_id="sttfail1", stake=0, challenger_paid=0, opponent_paid=0)
        b4.challenger_line = battle_engine.BATTLE_VOICE_FALLBACK_MARKER
        b4.opponent_line = "хоть одно живое слово"
        with patch("summarize.summarize_text_with_hf", AsyncMock(side_effect=RuntimeError("LLM down"))):
            s4 = await battle_engine.resolve_battle("sttfail1", bots=bot)
        assert s4["outcome"] == "opponent"

        # 5. Pending expiry refunds challenger only
        _create_battle_direct(battle_id="expire01", stake=200, status="pending", challenger_paid=200, opponent_paid=0)
        s5 = await battle_engine.resolve_battle("expire01", bots=bot)
        assert s5["outcome"] == "expired"
        assert await get_user_global_balance(db, 1001) == 1400.0

    # Cards still posted even when TTS fails
    assert len(posts_sent) == 4


@pytest.mark.asyncio
async def test_refund_all_active_battles_on_shutdown(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 500)
    await _seed_user(db, 2002, 500)

    b1 = _create_battle_direct(battle_id="shut0001", board_id="b", challenger_id=1001, opponent_id=2002, stake=300)
    b1.timer_task = asyncio.create_task(asyncio.sleep(60))

    refunded = await battle_engine.refund_all_active_battles()
    assert refunded == 2
    assert b1.resolved is True
    assert b1.timer_task is None
    assert not battle_engine._active_battles
    assert not battle_engine._board_active_battle
    assert not battle_engine._user_active_battle
    assert await get_user_global_balance(db, 1001) == 800.0
    assert await get_user_global_balance(db, 2002) == 800.0
