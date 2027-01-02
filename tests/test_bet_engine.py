# -*- coding: utf-8 -*-
"""Comprehensive async unit tests for bet_engine.py using isolated_test_db."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bet_engine
from common.database import get_abu_fund_total, get_user_global_balance
from common.db_pool import db_transaction


@pytest.fixture(autouse=True)
def _reset_bet_state():
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    bet_engine._user_bet_cooldowns.clear()
    yield
    for market in list(bet_engine._active_markets.values()):
        if market.poll_task and not market.poll_task.done():
            market.poll_task.cancel()
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    bet_engine._user_bet_cooldowns.clear()


def _make_message(user_id: int, text: str = "/bet", chat_id: int | None = None) -> MagicMock:
    msg = MagicMock()
    msg.from_user = SimpleNamespace(
        id=user_id,
        is_bot=False,
        username=f"real_{user_id}",
        full_name=f"Real Name {user_id}",
    )
    msg.chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id, type="private")
    msg.text = text
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    msg.bot.edit_message_text = AsyncMock()
    msg.reply = AsyncMock()
    sent_card = SimpleNamespace(chat=SimpleNamespace(id=msg.chat.id), message_id=8881)
    msg.answer = AsyncMock(return_value=sent_card)
    return msg


def _make_callback(user_id: int, data: str, chat_id: int | None = None, msg_id: int = 8881) -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, is_bot=False, username=f"real_{user_id}")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.edit_message_text = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id)
    cb.message.message_id = msg_id
    cb.message.edit_text = AsyncMock(
        return_value=SimpleNamespace(chat=SimpleNamespace(id=chat_id if chat_id is not None else user_id), message_id=msg_id)
    )
    cb.message.answer = AsyncMock(
        return_value=SimpleNamespace(chat=SimpleNamespace(id=chat_id if chat_id is not None else user_id), message_id=msg_id + 1)
    )
    return cb


async def _seed_user(
    db,
    user_id: int,
    balance: float = 0.0,
    board_id: str = "b",
    is_isolated: int = 0,
    posts_count: int = 5,
) -> None:
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Boards (board_id, name) VALUES (?, ?) ON CONFLICT(board_id) DO NOTHING",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, is_isolated, posts_count) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id, board_id) DO UPDATE SET balance = ?, is_isolated = ?, posts_count = ?",
            (user_id, board_id, balance, is_isolated, posts_count, balance, is_isolated, posts_count),
        )


async def _seed_post(
    db,
    post_num: int,
    *,
    board_id: str = "b",
    author_id: int = 5001,
    content: dict | None = None,
    ts: float | None = None,
) -> None:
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


def _create_market_direct(
    *,
    market_id: str = "bet00001",
    board_id: str = "b",
    market_type: str = "custom",
    creator_id: int = 1001,
    question: str = "Упадёт ли прод?",
    option_a: str = "Да",
    option_b: str = "Нет",
    anchor_post_num: int = 100,
    target_post_num: int = 115,
    created_at: float | None = None,
    bet_window: float = 300.0,
    max_window: float = 420.0,
    phase: str = "betting",
) -> bet_engine.BetMarket:
    now = created_at if created_at is not None else time.time()
    market = bet_engine.BetMarket(
        market_id=market_id,
        board_id=board_id,
        market_type=market_type,
        creator_id=creator_id,
        question=question,
        option_a=option_a,
        option_b=option_b,
        created_at=now,
        bet_close_at=now + bet_window,
        expires_at=now + max_window,
        anchor_post_num=anchor_post_num,
        target_post_num=target_post_num,
        phase=phase,
        cards=[(creator_id, 8881)],
    )
    bet_engine._active_markets[market_id] = market
    bet_engine._board_active_market[board_id] = market_id
    return market


@pytest.mark.asyncio
async def test_hub_custom_validation_xss_escape_cooldown_and_anonymity(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 1001, 1000)
    await _seed_user(db, 1002, 1000)

    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # Empty /bet opens interactive hub with 3 preset buttons
        m_hub = _make_message(1001, "/bet")
        await bet_engine.cmd_bet(m_hub, board_id="b")
        m_hub.answer.assert_awaited_once()
        hub_kb = m_hub.answer.call_args.kwargs["reply_markup"]
        cb_data_all = [btn.callback_data for row in hub_kb.inline_keyboard for btn in row]
        assert "bet:preset:even_odd" in cb_data_all
        assert "bet:preset:double" in cb_data_all
        assert "bet:preset:ai_roast" in cb_data_all

        # Validation failures
        for bad_text in (
            "/bet корот | А | Б",
            "/bet Валидный вопрос |  | Б",
            "/bet Валидный вопрос | " + ("А" * 33) + " | Б",
            "/bet Валидный вопрос | Да | да",
            "/bet Валидный вопрос без разделителей",
        ):
            m_bad = _make_message(1001, bad_text)
            await bet_engine.cmd_bet(m_bad, board_id="b")
            m_bad.reply.assert_awaited_once()
            assert not bet_engine._active_markets

        # Valid custom market with HTML tags escaped and zero real TG IDs/names leaked
        m_ok = _make_message(1001, "/bet <script>alert(1)</script> будет? | <b>Да</b> | Нет")
        await bet_engine.cmd_bet(m_ok, board_id="b")
        assert len(bet_engine._active_markets) == 1
        card_html = m_ok.answer.call_args.args[0]
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in card_html
        assert "&lt;b&gt;Да&lt;/b&gt;" in card_html
        assert "<script>" not in card_html
        assert "1001" not in card_html
        assert "real_1001" not in card_html
        assert "Анон [" in card_html

        # Second market on same board rejected
        m_dup = _make_message(1002, "/bet Второй рынок? | А | Б")
        await bet_engine.cmd_bet(m_dup, board_id="b")
        assert "уже идёт тотализатор" in m_dup.reply.call_args.args[0]

        # Creator hits 5-min cooldown even after market cleared
        bet_engine._active_markets.clear()
        bet_engine._board_active_market.clear()
        m_cd = _make_message(1001, "/bet Снова вопрос? | Да | Нет")
        await bet_engine.cmd_bet(m_cd, board_id="b")
        assert "Кулдаун" in m_cd.reply.call_args.args[0]


@pytest.mark.asyncio
async def test_bet_hub_preset_mutes_and_isolation(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 2001, 500, is_isolated=1)
    await _seed_user(db, 2002, 500)
    await _seed_user(db, 2003, 500)
    await _seed_user(db, 2004, 500)
    await _seed_post(db, 100)

    with patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # Isolated user blocked
        m_iso = _make_message(2001, "/bet even_odd")
        await bet_engine.cmd_bet(m_iso, board_id="b")
        assert "самоизоляции" in m_iso.reply.call_args.args[0]
        assert not bet_engine._active_markets

        # Public-muted blocked
        with patch("bet_engine._check_mute_state", AsyncMock(return_value=(True, False))):
            m_pm = _make_message(2002, "/bet double")
            await bet_engine.cmd_bet(m_pm, board_id="b")
            assert "Замученным" in m_pm.reply.call_args.args[0]
            assert not bet_engine._active_markets

        # Shadow-muted silently faked without creating market or leaking shadow mute
        with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, True))):
            m_sm = _make_message(2003, "/bet ai_roast")
            await bet_engine.cmd_bet(m_sm, board_id="b")
            reply_txt = m_sm.reply.call_args.args[0]
            assert "теневой" not in reply_txt.lower()
            assert "shadow" not in reply_txt.lower()
            assert not bet_engine._active_markets

        # Hub preset button launches even_odd anchored at current board MAX(post_num)=100
        with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))):
            cb_hub = _make_callback(2004, "bet:hub")
            await bet_engine.cb_bet_hub(cb_hub, board_id="b")
            cb_hub.message.edit_text.assert_awaited_once()

            cb_pre = _make_callback(2004, "bet:preset:even_odd")
            await bet_engine.cb_bet_preset(cb_pre, board_id="b")
            assert len(bet_engine._active_markets) == 1
            market = next(iter(bet_engine._active_markets.values()))
            assert market.market_type == "even_odd"
            assert market.anchor_post_num == 100
            assert market.target_post_num == 115
            assert "секунда отправки" in market.question.lower()
            assert "будет чётным" not in market.question.lower()
            card_txt = bet_engine._format_market_card(market)
            assert "секунды" in card_txt.lower()
            assert "чётная или нечётная" in card_txt.lower()


@pytest.mark.asyncio
async def test_stake_side_lock_cap_insufficient_and_ledger(isolated_test_db):
    db = isolated_test_db
    for uid, bal in ((3001, 2500), (3002, 50)):
        await _seed_user(db, uid, bal)

    market = _create_market_direct(market_id="stake001")
    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        # Stake below minimum rejected
        await bet_engine.cb_bet_pick(_make_callback(3001, "bet:pick:stake001:a:50"), board_id="b")
        assert 3001 not in market.bet_amounts

        # 4 x 500 = 2000 accepted
        for expected in (500, 1000, 1500, 2000):
            await bet_engine.cb_bet_pick(_make_callback(3001, "bet:pick:stake001:a:500"), board_id="b")
            assert market.bet_amounts[3001] == expected

        # Exceeding BET_MAX_PER_USER rejected
        await bet_engine.cb_bet_pick(_make_callback(3001, "bet:pick:stake001:a:100"), board_id="b")
        assert market.bet_amounts[3001] == 2000

        # Switching side (hedging) rejected
        await bet_engine.cb_bet_pick(_make_callback(3001, "bet:pick:stake001:b:100"), board_id="b")
        assert market.bet_sides[3001] == "a"
        assert market.bet_amounts[3001] == 2000

        # Insufficient balance rejected cleanly
        await bet_engine.cb_bet_pick(_make_callback(3002, "bet:pick:stake001:b:100"), board_id="b")
        assert 3002 not in market.bet_amounts
        assert await get_user_global_balance(db, 3002) == 50.0
        assert await get_user_global_balance(db, 3001) == 500.0

        async with db.execute(
            "SELECT COUNT(*), SUM(amount) FROM UserTransactions WHERE user_id = ? AND category = 'bet_stake'",
            (3001,),
        ) as cur:
            cnt, total = await cur.fetchone()
        assert cnt == 4
        assert total == -2000.0


@pytest.mark.asyncio
async def test_even_odd_race_guard_resolution_and_remainder_burn(isolated_test_db):
    db = isolated_test_db
    for uid, bal in ((4001, 1000), (4002, 1000), (4003, 1000)):
        await _seed_user(db, uid, bal)
    await _seed_post(db, 100)

    market = _create_market_direct(
        market_id="evenodd1",
        market_type="even_odd",
        question="Секунда отправки 1-го поста от #115 — чётная или нечётная?",
        option_a="Чёт",
        option_b="Нечёт",
        anchor_post_num=100,
        target_post_num=115,
        bet_window=300.0,
        max_window=900.0,
    )
    bot = MagicMock(edit_message_text=AsyncMock())
    posts_sent = []

    async def _fake_post(params):
        posts_sent.append(params)
        return 999

    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()), \
         patch("post_processor.process_new_post", side_effect=_fake_post):
        # 4001: 200 on Чёт (a), 4002: 100 on Чёт (a), 4003: 100 on Нечёт (b) -> pot=400, burn=40, dist=360? Wait:
        # Let's make rounding remainder non-zero: pot=500 -> burn=50, dist=450; winners 200+100=300 -> 300,150.
        # Better: pot=350 (200 vs 150? winners=200+100=300, losers=250 -> pot=550, burn=55, dist=495 -> 330,165).
        # Use 100 vs 100 vs 250 -> winners=200+100=300 (4001=200, 4002=100), loser=4003=200 -> pot=500, burn=50, dist=450.
        # For nonzero remainder: 4001=200(a), 4002=100(a), 4003=101? No, use quick amounts: 4001=250(a), 4002=100(a), 4003=100(b).
        # pot=450, burn=45, dist=405, winning_pot=350:
        # 4001=(250*405)//350 = 289, 4002=(100*405)//350 = 115, paid=404, remainder=1 -> abu_burn=46!
        await bet_engine.cb_bet_pick(_make_callback(4001, "bet:pick:evenodd1:a:250"), board_id="b")
        await bet_engine.cb_bet_pick(_make_callback(4002, "bet:pick:evenodd1:a:100"), board_id="b")
        await bet_engine.cb_bet_pick(_make_callback(4003, "bet:pick:evenodd1:b:100"), board_id="b")

        # Post reaches anchor+10 (=110): live race guard blocks late bet even before poll tick
        await _seed_post(db, 110)
        await bet_engine.cb_bet_pick(_make_callback(4003, "bet:pick:evenodd1:b:100"), board_id="b")
        assert market.bet_amounts[4003] == 100
        assert market.phase == "locked"

        # Target #115 skipped on another board, #117 (odd post number!) lands on an EVEN second (:02 -> 'a')
        await _seed_post(db, 117, ts=1_800_000_002.0)
        summary = await bet_engine.evaluate_market_step("evenodd1", bots=bot)
        second = await bet_engine.resolve_bet_market("evenodd1", winner_side="b", bots=bot)

    assert second is None
    assert summary is not None
    assert summary["winner_side"] == "a"
    assert "#117" in summary["resolution_note"]
    assert ":02" in summary["resolution_note"]
    assert "чётная" in summary["resolution_note"]
    assert summary["abu_burn"] == 46
    assert await get_user_global_balance(db, 4001) == 750 + 289
    assert await get_user_global_balance(db, 4002) == 900 + 115
    assert await get_user_global_balance(db, 4003) == 900
    assert await get_abu_fund_total(db) == 46

    # Announcement posted anonymously as system message (NOT marked is_ai)
    assert len(posts_sent) == 1
    assert posts_sent[0].user_id == 0
    assert posts_sent[0].content["is_system_message"] is True
    assert posts_sent[0].content["archive_allowed"] is True
    assert not posts_sent[0].content.get("is_ai")

    # Even post number (#220) landing on an ODD timestamp second (:03) resolves to 'b' (Нечёт)
    _create_market_direct(
        market_id="evenodd2",
        market_type="even_odd",
        question="Секунда отправки 1-го поста от #220 — чётная или нечётная?",
        option_a="Чёт",
        option_b="Нечёт",
        anchor_post_num=205,
        target_post_num=220,
        bet_window=300.0,
        max_window=900.0,
    )
    await _seed_post(db, 220, ts=1_800_000_003.0)
    with patch("post_processor.process_new_post", side_effect=_fake_post):
        odd_summary = await bet_engine.evaluate_market_step("evenodd2", bots=bot)
    assert odd_summary is not None
    assert odd_summary["winner_side"] == "b"
    assert ":03" in odd_summary["resolution_note"]
    assert "нечётная" in odd_summary["resolution_note"]


@pytest.mark.asyncio
async def test_double_preset_hit_no_hit_and_timeout_refund(isolated_test_db):
    db = isolated_test_db
    for uid in (5001, 5002):
        await _seed_user(db, uid, 1000)

    bot = MagicMock(edit_message_text=AsyncMock())
    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()), \
         patch("post_processor.process_new_post", AsyncMock(return_value=1)):
        # 1. Double hit (#200 ends in 00) resolves immediately as 'a' (Да)
        m1 = _create_market_direct(
            market_id="dblhit01", market_type="double", option_a="Да", option_b="Нет",
            anchor_post_num=196, bet_window=180.0, max_window=900.0,
        )
        await bet_engine.cb_bet_pick(_make_callback(5001, "bet:pick:dblhit01:a:100"), board_id="b")
        await bet_engine.cb_bet_pick(_make_callback(5002, "bet:pick:dblhit01:b:100"), board_id="b")
        await _seed_post(db, 197)
        await _seed_post(db, 198)
        # Betting closed after 2 posts
        await bet_engine.cb_bet_pick(_make_callback(5001, "bet:pick:dblhit01:a:100"), board_id="b")
        assert m1.bet_amounts[5001] == 100
        await _seed_post(db, 200)
        s1 = await bet_engine.evaluate_market_step("dblhit01", bots=bot)
        assert s1["winner_side"] == "a"
        assert "#200" in s1["resolution_note"]

        # 2. No double across 7 posts -> 'b' (Нет)
        m2 = _create_market_direct(
            market_id="dblno001", market_type="double", option_a="Да", option_b="Нет",
            anchor_post_num=300, bet_window=180.0, max_window=900.0,
        )
        await bet_engine.cb_bet_pick(_make_callback(5001, "bet:pick:dblno001:a:100"), board_id="b")
        await bet_engine.cb_bet_pick(_make_callback(5002, "bet:pick:dblno001:b:100"), board_id="b")
        for pn in (301, 302, 303, 304, 305, 306, 307):
            await _seed_post(db, pn)
        s2 = await bet_engine.evaluate_market_step("dblno001", bots=bot)
        assert s2["winner_side"] == "b"

        # 3. Timeout with fewer than 7 posts -> 100% refund
        now = time.time()
        m3 = _create_market_direct(
            market_id="dbltmo01", market_type="double", option_a="Да", option_b="Нет",
            anchor_post_num=400, created_at=now - 950.0, bet_window=180.0, max_window=900.0, phase="locked",
        )
        m3.bet_sides = {5001: "a", 5002: "b"}
        m3.bet_amounts = {5001: 100, 5002: 100}
        bal_before_1 = await get_user_global_balance(db, 5001)
        bal_before_2 = await get_user_global_balance(db, 5002)
        s3 = await bet_engine.evaluate_market_step("dbltmo01", now=now, bots=bot)
        assert s3["winner_side"] is None
        assert s3["refund_reason"] == "timeout"
        assert await get_user_global_balance(db, 5001) == bal_before_1 + 100
        assert await get_user_global_balance(db, 5002) == bal_before_2 + 100


@pytest.mark.asyncio
async def test_ai_roast_ignores_pre_close_and_plain_system_posts(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 6001, 1000)
    await _seed_user(db, 6002, 1000)
    t0 = time.time() - 250.0
    bot = MagicMock(edit_message_text=AsyncMock())

    with patch("post_processor.process_new_post", AsyncMock(return_value=1)):
        m1 = _create_market_direct(
            market_id="airoast1", market_type="ai_roast", option_a="Да", option_b="Нет",
            created_at=t0, bet_window=180.0, max_window=600.0,
        )
        m1.bet_sides = {6001: "a", 6002: "b"}
        m1.bet_amounts = {6001: 100, 6002: 100}

        # Pre-close AI post MUST be ignored (anti-frontrun)
        await _seed_post(
            db, 501, author_id=777,
            content={"type": "text", "text": "early roast", "is_ai": True, "persona_id": "cyberchad"},
            ts=t0 + 60.0,
        )
        # Post-close plain system announcement (author_id=0, is_system_message=True) MUST be ignored
        await _seed_post(
            db, 502, author_id=0,
            content={"type": "text", "text": "bet result", "is_system_message": True},
            ts=t0 + 210.0,
        )
        # Post-close normal user mentioning "Киберчед" MUST be ignored
        await _seed_post(
            db, 503, author_id=9191,
            content={"type": "text", "text": "Киберчед спит"},
            ts=t0 + 220.0,
        )
        assert await bet_engine.evaluate_market_step("airoast1", now=t0 + 260.0, bots=bot) is None
        assert m1.phase == "locked"

        # Real spontaneous AI persona post after bet_close_at resolves immediately as 'a' (Да)
        await _seed_post(
            db, 504, author_id=0,
            content={"type": "text", "text": "хаха лох", "is_ai": True, "is_sage": True, "persona_id": "cyberwaifu"},
            ts=t0 + 240.0,
        )
        s1 = await bet_engine.evaluate_market_step("airoast1", now=t0 + 260.0, bots=bot)
        assert s1["winner_side"] == "a"
        assert "#504" in s1["resolution_note"]

        # Late AI post after expires_at on another board MUST NOT count
        t2 = time.time() - 700.0
        await _seed_post(
            db, 505, board_id="a", author_id=777,
            content={"type": "text", "text": "too late", "is_ai": True, "persona_id": "shizik"},
            ts=t2 + 605.0,
        )
        m2 = _create_market_direct(
            market_id="airoast2", board_id="a", market_type="ai_roast", option_a="Да", option_b="Нет",
            created_at=t2, bet_window=180.0, max_window=600.0,
        )
        m2.bet_sides = {6001: "a", 6002: "b"}
        m2.bet_amounts = {6001: 100, 6002: 100}
        s2 = await bet_engine.evaluate_market_step("airoast2", now=t2 + 610.0, bots=bot)
        assert s2["winner_side"] == "b"


@pytest.mark.asyncio
async def test_custom_oracle_voting_quorum_tie_one_side_and_shutdown_refund(isolated_test_db):
    db = isolated_test_db
    for uid in (7001, 7002, 7003, 7004, 7005):
        await _seed_user(db, uid, 1000)
    bot = MagicMock(edit_message_text=AsyncMock())

    with patch("bet_engine._check_mute_state", AsyncMock(return_value=(False, False))), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()), \
         patch("post_processor.process_new_post", AsyncMock(return_value=1)):
        t0 = time.time() - 310.0

        # 1. Custom market transitions to voting, rejects vote-switching, settles with 3+ votes
        m1 = _create_market_direct(
            market_id="oracle01", market_type="custom", created_at=t0, bet_window=300.0, max_window=420.0,
        )
        m1.bet_sides = {7001: "a", 7002: "b"}
        m1.bet_amounts = {7001: 200, 7002: 200}
        assert await bet_engine.evaluate_market_step("oracle01", now=t0 + 310.0, bots=bot) is None
        assert m1.phase == "voting"

        await bet_engine.cb_bet_vote(_make_callback(7003, "bet:vote:oracle01:b"), board_id="b")
        await bet_engine.cb_bet_vote(_make_callback(7003, "bet:vote:oracle01:a"), board_id="b")
        assert m1.oracle_votes[7003] == "b"
        await bet_engine.cb_bet_vote(_make_callback(7004, "bet:vote:oracle01:b"), board_id="b")
        await bet_engine.cb_bet_vote(_make_callback(7005, "bet:vote:oracle01:a"), board_id="b")
        s1 = await bet_engine.evaluate_market_step("oracle01", now=t0 + 425.0, bots=bot)
        assert s1["winner_side"] == "b"
        assert s1["payouts"] == {7002: 360}
        assert s1["abu_burn"] == 40

        # 2. Fewer than 3 oracle votes -> 100% refund
        m2 = _create_market_direct(
            market_id="oracle02", market_type="custom", created_at=t0, bet_window=300.0, max_window=420.0, phase="voting",
        )
        await bet_engine.cb_bet_pick(_make_callback(7001, "bet:pick:oracle02:a:100"), board_id="b")  # closed
        m2.bet_sides = {7001: "a", 7002: "b"}
        m2.bet_amounts = {7001: 100, 7002: 100}
        m2.oracle_votes = {7003: "a", 7004: "a"}
        s2 = await bet_engine.evaluate_market_step("oracle02", now=t0 + 425.0, bots=bot)
        assert s2["winner_side"] is None
        assert s2["refund_reason"] == "no_quorum"

        # 3. Tie in oracle votes from NON-bettors -> 100% refund (bettors blocked from voting!)
        m3 = _create_market_direct(
            market_id="oracle03", market_type="custom", created_at=t0, bet_window=300.0, max_window=420.0, phase="voting",
        )
        m3.bet_sides = {7001: "a", 7002: "b"}
        m3.bet_amounts = {7001: 100, 7002: 100}
        m3.oracle_votes = {7003: "a", 7004: "b", 7005: "a"}
        await _seed_user(db, 7006, 1000)
        m3.oracle_votes[7006] = "b"
        s3 = await bet_engine.evaluate_market_step("oracle03", now=t0 + 425.0, bots=bot)
        assert s3["winner_side"] is None
        assert s3["refund_reason"] == "tie"

        # 4. Only one side has bettors -> 100% refund, 0 extra burn
        burn_before = await get_abu_fund_total(db)
        m4 = _create_market_direct(market_id="oneside1", market_type="custom")
        m4.bet_sides = {7001: "a"}
        m4.bet_amounts = {7001: 200}
        s4 = await bet_engine.resolve_bet_market("oneside1", winner_side="a", bots=bot)
        assert s4["refund_reason"] == "no_losers"
        assert s4["abu_burn"] == 0
        assert await get_abu_fund_total(db) == burn_before

        # 5. Graceful shutdown refunds active stakes and cancels polling tasks
        m5 = _create_market_direct(market_id="shut0001", market_type="custom")
        m5.poll_task = asyncio.create_task(asyncio.sleep(60))
        await bet_engine.cb_bet_pick(_make_callback(7001, "bet:pick:shut0001:a:250"), board_id="b")
        await bet_engine.cb_bet_pick(_make_callback(7002, "bet:pick:shut0001:b:500"), board_id="b")
        bal1_mid = await get_user_global_balance(db, 7001)
        bal2_mid = await get_user_global_balance(db, 7002)

        refunded_cnt = await bet_engine.refund_all_active_bets()
        assert refunded_cnt == 2
        assert m5.poll_task is None
        assert not bet_engine._active_markets
        assert await get_user_global_balance(db, 7001) == bal1_mid + 250
        assert await get_user_global_balance(db, 7002) == bal2_mid + 500
