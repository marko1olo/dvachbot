# -*- coding: utf-8 -*-
"""Wave 15 regression tests for bet, battle, court, witching_hour, ny_event, heist/loan, persona_roster & cyberchad_decision."""
from __future__ import annotations

import asyncio
import json
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError

import battle_engine
import bet_engine
import court_engine
import heist_and_loan_engine
import ny_event_engine
import shared_state
import witching_hour
from common import cyberchad_decision as dec_mod
from common.anon_identity import get_anon_id
from common.database import get_abu_fund_total, get_user_global_balance
from common.db_pool import db_transaction
from common.persona_roster import detect_requested_persona

MSK = timezone(timedelta(hours=3))


def _strip_combining(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


@pytest.fixture(autouse=True)
def _reset_wave15_state():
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
    heist_and_loan_engine.active_heist_lobbies.clear()
    heist_and_loan_engine.chat_active_heist.clear()
    heist_and_loan_engine._user_last_heist_ts.clear()
    witching_hour._last_ghost_post_ts.clear()
    witching_hour._last_any_ghost_ts = 0.0
    dec_mod.clear_decision_state()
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
    heist_and_loan_engine.active_heist_lobbies.clear()
    heist_and_loan_engine.chat_active_heist.clear()
    heist_and_loan_engine._user_last_heist_ts.clear()


async def _seed_user(
    db,
    uid: int,
    *,
    board_id: str = "b",
    balance: float = 1000.0,
    is_isolated: int = 0,
    posts_count: int = 5,
    created_at: float | None = 0.0,
    active_items: dict | None = None,
) -> None:
    ai_json = json.dumps(active_items or {}, ensure_ascii=False)
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Boards (board_id, name) VALUES (?, ?) ON CONFLICT(board_id) DO NOTHING",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, is_isolated, posts_count, created_at, active_items) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, board_id) DO UPDATE SET "
            "balance = excluded.balance, is_isolated = excluded.is_isolated, "
            "posts_count = excluded.posts_count, created_at = excluded.created_at, active_items = excluded.active_items",
            (uid, board_id, balance, is_isolated, posts_count, created_at, ai_json),
        )


async def _seed_post(
    db,
    post_num: int,
    author_id: int,
    *,
    board_id: str = "b",
    is_shadow: int = 0,
    ts: float | None = None,
    content: dict | None = None,
) -> None:
    raw = json.dumps(content or {"type": "text", "text": f"post {post_num}"}, ensure_ascii=False)
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Boards (board_id, name) VALUES (?, ?) ON CONFLICT(board_id) DO NOTHING",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, text_content, timestamp, is_shadow) "
            "VALUES (?, ?, 't1', ?, ?, ?, ?, ?)",
            (post_num, board_id, author_id, raw, f"post {post_num}", ts if ts is not None else time.time(), is_shadow),
        )


def _make_cb(uid: int, data: str, *, chat_id: int = -1002827087363, chat_type: str = "channel", msg_id: int = 42) -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid, is_bot=False, username=f"u_{uid}")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock(side_effect=lambda chat_id, **kw: SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, type="private"), message_id=7001,
    ))
    cb.bot.edit_message_text = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=chat_id, type=chat_type)
    cb.message.message_id = msg_id
    cb.message.edit_text = AsyncMock()
    cb.message.answer = AsyncMock()
    return cb


@pytest.mark.asyncio
async def test_channel_tap_never_edits_or_posts_in_channel(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, balance=1000.0, posts_count=10)
    await _seed_user(db, 2002, balance=1000.0, posts_count=10)
    await _seed_post(db, 500, 2002)

    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()), \
         patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()), \
         patch("battle_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("battle_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        cb_bet_hub = _make_cb(1001, "bet:hub")
        await bet_engine.cb_bet_hub(cb_bet_hub, board_id="b")
        cb_bet_hub.message.edit_text.assert_not_called()
        cb_bet_hub.message.answer.assert_not_called()
        assert cb_bet_hub.bot.send_message.call_args.kwargs["chat_id"] == 1001
        assert "личке" in cb_bet_hub.answer.call_args.args[0]

        cb_bet_pre = _make_cb(1001, "bet:preset:even_odd")
        await bet_engine.cb_bet_preset(cb_bet_pre, board_id="b")
        cb_bet_pre.message.edit_text.assert_not_called()
        cb_bet_pre.message.answer.assert_not_called()
        assert cb_bet_pre.bot.send_message.call_args.kwargs["chat_id"] == 1001

        cb_court_info = _make_cb(1001, "court:info")
        await court_engine.cb_court_info(cb_court_info, board_id="b")
        cb_court_info.message.edit_text.assert_not_called()
        cb_court_info.message.answer.assert_not_called()
        assert cb_court_info.bot.send_message.call_args.kwargs["chat_id"] == 1001

        cb_court_q = _make_cb(1001, "court:quick:500")
        await court_engine.cb_court_quick(cb_court_q, board_id="b")
        cb_court_q.message.edit_text.assert_not_called()
        cb_court_q.message.answer.assert_not_called()
        assert cb_court_q.bot.send_message.call_args.kwargs["chat_id"] == 1001

        cb_battle_hub = _make_cb(1001, "battle:hub")
        await battle_engine.cb_battle_hub(cb_battle_hub, board_id="b")
        cb_battle_hub.message.edit_text.assert_not_called()
        cb_battle_hub.message.answer.assert_not_called()
        assert cb_battle_hub.bot.send_message.call_args.kwargs["chat_id"] == 1001

        cb_battle_q = _make_cb(1001, "battle:quick:500:250")
        await battle_engine.cb_battle_quick(cb_battle_q, board_id="b")
        cb_battle_q.message.edit_text.assert_not_called()
        cb_battle_q.message.answer.assert_not_called()
        assert cb_battle_q.bot.send_message.call_args_list[0].kwargs["chat_id"] == 1001

    # Forbidden DM on channel tap rolls back bet/court cooldowns & shows clean hint
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    bet_engine._user_bet_cooldowns.clear()
    cb_forb = _make_cb(1001, "bet:preset:even_odd")
    cb_forb.bot.send_message = AsyncMock(side_effect=TelegramForbiddenError(method=MagicMock(), message="blocked"))
    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        await bet_engine.cb_bet_preset(cb_forb, board_id="b")
    assert not bet_engine._active_markets
    assert 1001 not in bet_engine._user_bet_cooldowns
    assert "/bet" in cb_forb.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_bet_refund_copy_filters_rotation_oracle_min_posts_and_iso(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, balance=1000.0, posts_count=10)
    await _seed_user(db, 1002, balance=1000.0, posts_count=10)
    await _seed_user(db, 1003, balance=1000.0, posts_count=1)  # <3 posts oracle blocked
    await _seed_user(db, 1004, balance=1000.0, is_isolated=1, posts_count=10)

    # 1. Refund card never screams ПОБЕДА and drops divider clutter
    m_ref = bet_engine.BetMarket(
        market_id="refcard1", board_id="b", market_type="even_odd", creator_id=1001,
        question="Чёт или нечёт?", option_a="Чёт", option_b="Нечёт",
        created_at=time.time(), bet_close_at=time.time() + 60, expires_at=time.time() + 300,
        anchor_post_num=100, target_post_num=115,
        bet_sides={1001: "a", 1002: "a"}, bet_amounts={1001: 250, 1002: 200},
        creator_label=f"Анон [{get_anon_id(1001)}]",
    )
    bet_engine._active_markets["refcard1"] = m_ref
    bet_engine._board_active_market["b"] = "refcard1"
    # User enables isolation mid-market -> label refreshed at resolution time
    await _seed_user(db, 1001, balance=550.0, is_isolated=1, posts_count=10)
    summary = await bet_engine.resolve_bet_market("refcard1", winner_side="b", bots=None)
    assert summary["refund_reason"] == "no_winners"
    assert m_ref.creator_label == "Анон"
    card = bet_engine._format_result_card(m_ref, summary)
    assert "ПОБЕДА" not in card
    assert "━━━" not in card
    assert "Ставки вернули" in card
    assert "↩️ Возврат" in list(bet_engine._recent_results["b"])[0]
    assert "Возврат 100%" in bet_engine._format_closed_card_summary(m_ref, summary)

    # 2. even_odd & double ignore AI (author_id=0) and shadow posts
    await _seed_post(db, 215, 0, is_shadow=0)
    await _seed_post(db, 216, 2002, is_shadow=1)
    assert await bet_engine._find_first_post_at_or_after_with_ts(db, "b", 215) is None
    await _seed_post(db, 217, 2002, is_shadow=0, ts=1_800_000_002.0)
    assert (await bet_engine._find_first_post_at_or_after_with_ts(db, "b", 215))[0] == 217
    assert await bet_engine._get_posts_after_anchor(db, "b", 214, 10) == [217]

    # 3. Deterministic slot rotation across restarts
    assert bet_engine._derive_slot_rotation_idx("2027-01-02:15:00") == 0
    assert bet_engine._derive_slot_rotation_idx("2027-01-02:18:30") == 1
    assert bet_engine._derive_slot_rotation_idx("2027-01-03:15:00") == 2

    # 4. Oracle voting rejects <3 posts and refresh rejects isolated user
    m_orc = bet_engine.BetMarket(
        market_id="orcmin01", board_id="b", market_type="custom", creator_id=1002,
        question="Будет ли дождь?", option_a="Очень длинный вариант А", option_b="Б",
        created_at=time.time() - 310, bet_close_at=time.time() - 10, expires_at=time.time() + 120,
        phase="voting",
    )
    bet_engine._active_markets["orcmin01"] = m_orc
    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))):
        cb_new = _make_cb(1003, "bet:vote:orcmin01:a", chat_id=1003, chat_type="private")
        await bet_engine.cb_bet_vote(cb_new, board_id="b")
        assert 1003 not in m_orc.oracle_votes
        assert "минимум 3" in cb_new.answer.call_args.args[0]

        cb_iso_ref = _make_cb(1004, "bet:refresh:orcmin01", chat_id=1004, chat_type="private")
        await bet_engine.cb_bet_refresh(cb_iso_ref, board_id="b")
        assert "самоизоляции" in cb_iso_ref.answer.call_args.args[0]

    # Button truncation includes ellipsis instead of hard raw cut
    m_orc.phase = "betting"
    kb = bet_engine._build_market_keyboard(m_orc)
    assert "…" in kb.inline_keyboard[0][0].text


@pytest.mark.asyncio
async def test_battle_double_stt_refund_shuffle_photo_sticker_shadow_and_iso(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, balance=500.0)
    await _seed_user(db, 2002, balance=500.0)
    await _seed_post(db, 601, 2002, is_shadow=1)
    assert await battle_engine._resolve_post_by_num(601, board_id="b") == (None, None, None)

    # 1. Double STT failure -> 100% refund, 0 LLM calls, 0 burn
    b1 = battle_engine.BattleDuel(
        battle_id="dblstt01", board_id="b", post_num=10, challenger_id=1001, opponent_id=2002,
        stake=250, excerpt="повод", created_at=time.time(), accept_expires_at=time.time() + 100,
        submit_expires_at=time.time() + 90, status="active", challenger_paid=250, opponent_paid=250,
        challenger_line=battle_engine.BATTLE_VOICE_FALLBACK_MARKER,
        opponent_line=battle_engine.BATTLE_VOICE_FALLBACK_MARKER,
        challenger_label=f"Анон [{get_anon_id(1001)}]",
        opponent_label=f"Анон [{get_anon_id(2002)}]",
    )
    battle_engine._active_battles["dblstt01"] = b1
    await _seed_user(db, 1001, balance=500.0, is_isolated=1)  # enabled mid-duel
    with patch("summarize.summarize_text_with_hf", AsyncMock()) as mock_llm:
        s1 = await battle_engine.resolve_battle("dblstt01", bots=None)
    mock_llm.assert_not_called()
    assert s1["outcome"] == "no_submissions"
    assert s1["abu_burn"] == 0
    assert await get_user_global_balance(db, 1001) == 750.0
    assert await get_user_global_balance(db, 2002) == 750.0
    assert b1.challenger_label == "Анон"

    # 2. Shuffled judge order maps winner & verdict labels back correctly
    b2 = battle_engine.BattleDuel(
        battle_id="shuf0001", board_id="b", post_num=11, challenger_id=1001, opponent_id=2002,
        stake=0, excerpt="спор", created_at=time.time(), accept_expires_at=time.time() + 100,
        challenger_line="Панч первого", opponent_line="Панч второго",
    )
    llm_resp = json.dumps({"winner": "challenger", "verdict": "Анон №1 уничтожил Анона №2 без шансов."})
    with patch("battle_engine.secrets.randbelow", return_value=1), \
         patch("summarize.summarize_text_with_hf", AsyncMock(return_value=llm_resp)) as mock_llm:
        winner, verdict = await battle_engine._judge_duel_with_llm(b2, "cyberchad")
    sent_payload = mock_llm.call_args.args[1]
    assert "Анон №1 (challenger): Панч второго" in sent_payload
    assert winner == "opponent"
    assert "Анон №2 уничтожил Анона №1" in verdict

    # 3. Captionless photo/sticker captured by IsActiveBattleReplyFilter
    b3 = battle_engine.BattleDuel(
        battle_id="med00001", board_id="b", post_num=12, challenger_id=1001, opponent_id=2002,
        stake=0, excerpt="x", created_at=time.time(), accept_expires_at=time.time() + 100,
        submit_expires_at=time.time() + 90, status="active",
        prompt_message_ids={(1001, 555)},
    )
    battle_engine._active_battles["med00001"] = b3
    battle_engine._user_active_battle[1001] = "med00001"
    flt = battle_engine.IsActiveBattleReplyFilter()
    for extra in ({"photo": [SimpleNamespace(file_id="p1")]}, {"sticker": SimpleNamespace(file_id="s1")}):
        msg = SimpleNamespace(
            from_user=SimpleNamespace(id=1001),
            reply_to_message=SimpleNamespace(chat=SimpleNamespace(id=1001), message_id=555),
            text=None, caption=None, voice=None, video_note=None, audio=None,
            photo=extra.get("photo"), sticker=extra.get("sticker"), reply=AsyncMock(),
        )
        assert await flt(msg) is True
        await battle_engine.handle_active_battle_reply(msg)
        msg.reply.assert_awaited_once()

    # 4. Shadow-muted opponent blocked on creation and /battle_say stealth-accepted
    with patch("battle_engine._check_mute_state", AsyncMock(return_value=(False, True))):
        b_fail, b_err = await battle_engine._create_battle_challenge(
            bot=MagicMock(id=999), db=db, b_id="b", caller_id=1002,
            post_num=13, opponent_id=2003, post_data={"content": "hi"}, stake=0,
        )
        assert b_fail is None
        assert "недоступен" in b_err
        m_say = SimpleNamespace(from_user=SimpleNamespace(id=1001), text="/battle_say мой панч", reply=AsyncMock())
        await battle_engine.cmd_battle_say(m_say)
        assert b3.challenger_line is None
        assert "принят" in m_say.reply.call_args.args[0].lower()


@pytest.mark.asyncio
async def test_court_shadow_filter_iso_recheck_and_send_failure_rollback(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, balance=500.0, posts_count=10)
    await _seed_user(db, 2002, balance=500.0, posts_count=10)
    await _seed_post(db, 777, 2002, is_shadow=1)
    assert await court_engine._resolve_post_by_num(777, board_id="b") == (None, None, None)

    await _seed_post(db, 778, 2002, is_shadow=0)
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=1001, is_bot=False)
    msg.chat = SimpleNamespace(id=1001, type="private")
    msg.text = "/court"
    msg.reply = AsyncMock()
    msg.reply_to_message = SimpleNamespace(chat=SimpleNamespace(id=1001), message_id=9, text="hi", caption=None)
    msg.answer = AsyncMock(side_effect=RuntimeError("TG down"))
    with patch("court_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("court_engine._resolve_reply_target", AsyncMock(return_value=(778, 2002, {"content": "hi", "timestamp": time.time()}))):
        with pytest.raises(RuntimeError, match="TG down"):
            await court_engine.cmd_court(msg, board_id="b")
    assert not court_engine._active_trials
    assert 1001 not in court_engine._user_court_cooldowns
    assert 2002 not in court_engine._defendant_court_cooldowns

    # Mid-trial isolation hides defendant tag on resolution card
    t = court_engine.CourtTrial(
        trial_id="isocrt01", board_id="b", post_num=778, defendant_id=2002, initiator_id=1001,
        excerpt="hi", created_at=time.time(), expires_at=time.time() + 300,
        defendant_label=f"Анон [{get_anon_id(2002)}]",
    )
    court_engine._active_trials["isocrt01"] = t
    await _seed_user(db, 2002, balance=500.0, is_isolated=1, posts_count=10)
    await court_engine.resolve_court_trial("isocrt01", bots=None)
    assert t.defendant_label == "Анон"
    assert "━━━" not in court_engine._format_trial_card(t)


@pytest.mark.asyncio
async def test_witching_hour_html_escape_think_strip_and_board_weighting():
    night_ts = datetime(2026, 11, 15, 2, 30, 0, tzinfo=MSK).timestamp()
    send_mock = AsyncMock()
    fake_main = SimpleNamespace(
        board_data={
            "me": {"users": {"active": {1, 2, 3, 4, 5}, "banned": set()}},
            "b": {"users": {"active": set(range(100, 120)), "banned": set()}},
        },
        state={"post_counter": 50},
        format_header=AsyncMock(return_value="HDR"),
        send_message_to_users=send_mock,
        BroadcastConfig=shared_state.BroadcastConfig,
        get_board_chunk=AsyncMock(return_value="ctx"),
    )
    fake_cfg = {"me": {"token": "fake_me_tok"}, "b": {"token": "fake_b_tok"}}
    bot_b = SimpleNamespace(token="fake_b_tok")
    with patch.dict("common.board_config.BOARD_CONFIG", fake_cfg, clear=False), \
         patch("witching_hour.time.time", return_value=night_ts), \
         patch("witching_hour.is_witching_hour_active", return_value=True), \
         patch("witching_hour.random.random", return_value=0.01), \
         patch("summarize.summarize_text_with_hf", AsyncMock(return_value="<think>secret</think>Тьма <script> & шум")), \
         patch("common.database.create_post", AsyncMock(return_value=51)):
        ok = await witching_hour._run_ghost_tick(bot_b, _main=fake_main)
    assert ok is True
    cfg = send_mock.call_args.args[0]
    assert cfg.board_id == "b"  # tiny 5-user /me/ skipped when 20-user /b/ is active
    stripped = _strip_combining(cfg.content["text"])
    assert "secret" not in stripped
    assert "<script>" not in stripped
    assert "&lt;script&gt;" in stripped
    assert "&amp;" in stripped


@pytest.mark.asyncio
async def test_ny_event_age_fallback_extinguisher_cap_tx_desc_and_heli_sync(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    # Veteran with NULL/0 created_at, only 1 post, but post is 5 days old -> eligible!
    await _seed_user(db, 81001, board_id="b", balance=0.0, created_at=0.0, active_items={"extinguisher_obep": True, "extinguisher_obep_charges": 3})
    await _seed_user(db, 81001, board_id="int", balance=0.0, created_at=0.0, active_items={})
    await _seed_post(db, 9001, 81001, ts=now - 5 * 86400)

    elig, reason, _, age_sec = await ny_event_engine._check_gift_eligibility(db, 81001, now)
    assert elig is True, reason
    assert age_sec >= 4 * 86400

    # Fund low -> fallback 1 000 ₪ recorded accurately in tx description & extinguisher capped at 3
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500') "
            "ON CONFLICT(key) DO UPDATE SET value = '500'"
        )
    with patch("ny_event_engine._is_ny_event_active", return_value=True), \
         patch("ny_event_engine._roll_ny_surprise", return_value=(None, {}, 0)), \
         patch("lootbox_engine.roll_gold_safe", return_value=("g", "G", "r", {}, 0)), \
         patch("lootbox_engine.roll_trash_lootbox", return_value=("t", "T", "r", {}, 0)):
        res = await ny_event_engine.claim_ny_gift(db, 81001, board_id="b", now_ts=now)
    assert res["ok"] is True
    assert res["used_fallback"] is True
    async with db.execute("SELECT active_items FROM Users WHERE user_id = 81001 AND board_id = 'b'") as cur:
        ai_b = json.loads((await cur.fetchone())[0])
    assert ai_b["extinguisher_obep_charges"] == 3
    async with db.execute("SELECT description FROM UserTransactions WHERE user_id = 81001 AND category = 'ny_gift'") as cur:
        tx_desc = (await cur.fetchone())[0]
    assert "1 000 ₪" in tx_desc
    assert "2 027 ₪" not in tx_desc

    # Helicopter bonus trash lootbox syncs combat items across sibling boards
    async with db_transaction(db):
        await db.execute("UPDATE GlobalStats SET value = '100000' WHERE key = 'abu_yacht_fund'")
    with patch("ny_event_engine.random.random", return_value=0.0), \
         patch("ny_event_engine.random.randint", return_value=5), \
         patch("lootbox_engine.roll_trash_lootbox", return_value=("shit", "Кусок говна", "common", {"shit_gun": True}, 0)), \
         patch("ny_event_engine._publish_ny_board_post", AsyncMock(return_value=123)), \
         patch("ny_event_engine._send_dm_safe", AsyncMock(return_value=True)):
        heli = await ny_event_engine.execute_helicopter_money_drop(db, bots={}, now_ts=now, fixed_amount=500)
    assert heli["status"] == "success"
    async with db.execute("SELECT active_items FROM Users WHERE user_id = 81001 AND board_id = 'int'") as cur:
        ai_int = json.loads((await cur.fetchone())[0])
    assert ai_int.get("shit_gun") is True


@pytest.mark.asyncio
async def test_heist_loan_dirty_balance_and_joiner_cooldown(isolated_test_db):
    db = isolated_test_db
    # Clean balance is 0, BankDeposits is 0, but user holds 50,000 dirty_balance on sibling board 'a'
    await _seed_user(db, 91001, board_id="b", balance=0.0, active_items={})
    await _seed_user(db, 91001, board_id="a", balance=0.0, active_items={"dirty_balance": 50_000.0})
    ok, msg, data = await heist_and_loan_engine.process_borrow_loan(db, 91001, 1000, board_id="b")
    assert ok is False
    assert data["error"] == "balance_too_high"
    assert "мечеными" in msg

    # Cancel path cancels timer_task; joiner on cooldown rejected from joining another lobby
    lobby = heist_and_loan_engine.HeistLobby("cancel_t1", 555, 91002, "Cap", board_id="b")
    lobby.timer_task = asyncio.create_task(asyncio.sleep(60))
    heist_and_loan_engine.active_heist_lobbies["cancel_t1"] = lobby
    heist_and_loan_engine.chat_active_heist[555] = "cancel_t1"
    res_cancel = await heist_and_loan_engine.resolve_heist("cancel_t1", bot=None, db=db)
    assert res_cancel["status"] == "cancelled"
    assert lobby.timer_task is None

    lobby2 = heist_and_loan_engine.HeistLobby("cd_join_t1", 556, 91003, "Cap2", board_id="b")
    heist_and_loan_engine.active_heist_lobbies["cd_join_t1"] = lobby2
    heist_and_loan_engine._user_last_heist_ts[91004] = time.time()
    cb_j = _make_cb(91004, "heist_join:cd_join_t1", chat_id=556, chat_type="supergroup")
    await heist_and_loan_engine.cb_heist_join(cb_j)
    assert 91004 not in lobby2.participants
    assert "следующий налёт" in cb_j.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_persona_roster_natural_verbs_and_decision_override():
    positives = [
        ("шизик а ну твое мнение", "bunker_schizo"),
        ("шизик че думаешь", "bunker_schizo"),
        ("думер твое мнение", "night_doomer"),
        ("олдфаг че думаешь", "oldfag_2007"),
        ("дознаватель а ну скажи", "interrogator"),
        ("товарищ майор, а ну скажи", "interrogator"),
    ]
    for txt, expected in positives:
        assert detect_requested_persona(txt) == expected, f"Failed for: {txt}"

    negatives = [
        "ты шизик",
        "этот думер достал",
        "обычный олдфаг в треде",
        "думер на заводе сидит",
    ]
    for txt in negatives:
        assert detect_requested_persona(txt) is None, f"False positive for: {txt}"

    # Decisions API returning respond=False on explicit author summon MUST be overridden
    fake_answers = {
        "should_respond": {"noul": 0.02, "confidence": 0.98},
        "trigger_kind": {"choice": "none", "confidence": 0.98},
        "target_mode": {"choice": "caller", "confidence": 0.9},
        "want_voice": {"noul": 0.9, "confidence": 0.9},
        "situation_tone": {"choice": "casual", "confidence": 0.8},
        "duration_tier": {"choice": "medium_22s", "confidence": 0.8},
        "is_prompt_injection": {"noul": 0.01, "confidence": 0.99},
    }
    dec = dec_mod._parse_decisions_answers(
        fake_answers, source="decisions_api", text="дознаватель а ну скажи",
        post_num=643544, parent_post_num=643512, parent_is_ai=False,
        has_caller_amulet=False, has_target_amulet=False, recent_fight_active=False,
    )
    assert dec.should_respond is True
    assert dec.trigger_kind == "direct_summon"
    assert dec.persona_hint == "interrogator"

    # Quoted summon + explicit negation stays False!
    dec_neg = dec_mod._parse_decisions_answers(
        fake_answers, source="decisions_api", text="> дознаватель скажи\nтолько не зовите киберчеда",
        post_num=643545, parent_post_num=None, parent_is_ai=False,
        has_caller_amulet=False, has_target_amulet=False, recent_fight_active=False,
    )
    assert dec_neg.should_respond is False
