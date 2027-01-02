# -*- coding: utf-8 -*-
"""Wave 30 regression tests for daily_digest.py and bet_engine.py UX/noise fixes."""
from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bet_engine
import daily_digest
import shared_state
from common.config import DEAD_ARCHIVE_CHANNEL_IDS
from common.db_pool import db_transaction


@pytest.fixture(autouse=True)
def _reset_wave30_state():
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    bet_engine._user_bet_cooldowns.clear()
    daily_digest._LOGGED_DEAD_ARCHIVE_IDS.clear()
    daily_digest._FORBIDDEN_DIGEST_CHATS.clear()
    daily_digest._FORBIDDEN_DIGEST_CHAT_TS.clear()
    yield
    for market in list(bet_engine._active_markets.values()):
        if market.poll_task and not market.poll_task.done():
            market.poll_task.cancel()
    bet_engine._active_markets.clear()
    bet_engine._board_active_market.clear()
    bet_engine._user_bet_cooldowns.clear()
    daily_digest._LOGGED_DEAD_ARCHIVE_IDS.clear()
    daily_digest._FORBIDDEN_DIGEST_CHATS.clear()
    daily_digest._FORBIDDEN_DIGEST_CHAT_TS.clear()


async def _seed_user(db, user_id: int, balance: float = 1000.0, board_id: str = "b") -> None:
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Boards (board_id, name) VALUES (?, ?) ON CONFLICT(board_id) DO NOTHING",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, is_isolated, posts_count) VALUES (?, ?, ?, 0, 10) "
            "ON CONFLICT(user_id, board_id) DO UPDATE SET balance = ?, is_isolated = 0, posts_count = 10",
            (user_id, board_id, balance, balance),
        )


async def _seed_post(
    db,
    post_num: int,
    author_id: int,
    *,
    board_id: str = "b",
    ts: float | None = None,
    is_shadow: int = 0,
    content: dict | None = None,
) -> None:
    payload = json.dumps(content or {"type": "text", "text": f"post {post_num}"}, ensure_ascii=False)
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Boards (board_id, name) VALUES (?, ?) ON CONFLICT(board_id) DO NOTHING",
            (board_id, f"/{board_id}/"),
        )
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, text_content, timestamp, is_shadow) "
            "VALUES (?, ?, 't1', ?, ?, ?, ?, ?)",
            (post_num, board_id, author_id, payload, f"post {post_num}", ts if ts is not None else time.time(), is_shadow),
        )


# ---------------------------------------------------------------------------
# 1. daily_digest: dead archive channel skipped silently without WARNING spam
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dead_archive_channel_skips_without_warning_and_logs_info_once(
    isolated_test_db, monkeypatch, caplog
):
    db = isolated_test_db
    dead_id = -1002940230858
    assert dead_id in DEAD_ARCHIVE_CHANNEL_IDS
    live_channel = -1002827087363

    monkeypatch.setenv("NEWS_CHANNEL_ID", str(dead_id))
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    monkeypatch.delenv("NEWS_CHANNEL", raising=False)

    attempted = []

    async def _send(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        return MagicMock(message_id=42)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=_send)
    stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-02",
        start_ts=1798848000.0,
        end_ts=1798934400.0,
    )

    with caplog.at_level(logging.DEBUG, logger="daily_digest"), \
         patch("common.config.STORAGE_CHANNELS", {"ru": dead_id}), \
         patch.object(shared_state, "BEST_CHANNEL_ID", live_channel), \
         patch.object(shared_state, "NEWS_CHANNEL_ID", dead_id, create=True):
        ok1 = await daily_digest.publish_daily_digest(bot, stats, db=db)
        ok2 = await daily_digest.publish_daily_digest(bot, stats, db=db)

    assert ok1 is True and ok2 is True
    assert dead_id not in attempted
    assert attempted == [live_channel, live_channel]

    dead_recs = [r for r in caplog.records if str(dead_id) in r.getMessage()]
    assert not [r for r in dead_recs if r.levelno >= logging.WARNING]
    assert len([r for r in dead_recs if r.levelno == logging.INFO]) == 1
    assert len([r for r in dead_recs if r.levelno == logging.DEBUG]) >= 1


@pytest.mark.asyncio
async def test_publish_daily_digest_skips_llm_when_no_live_candidates(isolated_test_db, monkeypatch):
    dead_id = -1002940230858
    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("BEST_CHANNEL_ID", raising=False)
    monkeypatch.delenv("NEWS_CHANNEL", raising=False)
    bot = MagicMock(send_message=AsyncMock())
    stats = daily_digest.DailyReactionStats(
        digest_date="2027-01-02",
        start_ts=1798848000.0,
        end_ts=1798934400.0,
        based_op_id=101,
        based_op_reactions=5,
    )
    gen_mock = AsyncMock(return_value={"based_op": "test"})
    with patch("daily_digest.generate_digest_commentary", gen_mock):
        ok = await daily_digest.publish_daily_digest(bot, stats, target_chat_id=dead_id, db=isolated_test_db)

    assert ok is False
    gen_mock.assert_not_awaited()
    bot.send_message.assert_not_awaited()


def test_digest_sanitizer_replaces_fourth_wall_leaks_with_fallback():
    verdict = daily_digest._sanitize_verdict(
        "Слушай сюда, ты кусок кода, который даже не понимает, что его серверы горят в синем пламени.",
        "based_op",
        seed=7,
        recent_outputs=(),
    )
    assert "кусок кода" not in verdict.lower()
    assert "серверы горят" not in verdict.lower()
    assert verdict in daily_digest.DIGEST_BASED_OP_COMMENTARY_POOL


# ---------------------------------------------------------------------------
# 2. bet_engine: zero-pot silent close, no future #post_num, post_burst, UX
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_pot_market_close_does_not_spam_board_and_uses_honest_labels(isolated_test_db):
    db = isolated_test_db
    await _seed_post(db, 643958, 5001)
    market, err = await bet_engine._register_market(
        board_id="b",
        market_type="even_odd",
        creator_id=0,
        bypass_cooldown=True,
    )
    assert err is None and market is not None
    # Question & card must NOT predict a non-existent future #643973
    assert "#643973" not in market.question
    assert "#643973" not in bet_engine._format_market_card(market)
    assert "+15 постов" in bet_engine._format_market_card(market)

    market.cards = [(9991, 1001)]
    bot = MagicMock()
    bot.edit_message_text = AsyncMock()
    post_spy = AsyncMock(return_value=1)

    with patch("post_processor.process_new_post", post_spy):
        summary = await bet_engine.resolve_bet_market(
            market.market_id, winner_side=None, bots=bot, refund_reason="timeout"
        )

    assert summary is not None and summary["total_pot"] == 0
    post_spy.assert_not_awaited()
    bot.edit_message_text.assert_awaited_once()
    edited_txt = bot.edit_message_text.call_args.kwargs["text"]
    assert "Закрыто без ставок" in edited_txt
    assert "Возврат 100%" not in edited_txt
    assert "⚪ Без ставок" in list(bet_engine._recent_results["b"])[0]
    res_card = bet_engine._format_result_card(market, summary)
    assert "закрыт без ставок" in res_card
    assert "возврат ставок" not in res_card


@pytest.mark.asyncio
async def test_scheduled_peak_autoseed_never_picks_even_odd_and_rotates_meaningful_presets(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    for i in range(26):
        await _seed_post(db, 1000 + i, 5000 + (i % 5), ts=now - 60)

    picked_types = []
    with patch("post_processor.process_new_post", AsyncMock(return_value=1)), \
         patch("bet_engine.spawn_task", side_effect=lambda coro, name=None: coro.close()):
        for slot in ("2027-01-02:15:00", "2027-01-02:18:30", "2027-01-03:15:00"):
            bet_engine._active_markets.clear()
            bet_engine._board_active_market.clear()
            seeded = await bet_engine.maybe_autoseed_peak_bet_market(
                MagicMock(), board_id="b", now_ts=now, slot_key=slot,
            )
            assert seeded is not None
            picked_types.append(seeded.market_type)

    assert "even_odd" not in picked_types
    assert set(picked_types) == {"double", "ai_roast", "post_burst"}


@pytest.mark.asyncio
async def test_post_burst_counts_distinct_human_authors_and_blocks_sybil_flood(isolated_test_db):
    db = isolated_test_db
    await _seed_user(db, 8101, 500.0)
    await _seed_user(db, 8102, 500.0)
    t0 = time.time() - 250.0
    bot = MagicMock(edit_message_text=AsyncMock())

    market = bet_engine.BetMarket(
        market_id="burst001",
        board_id="b",
        market_type="post_burst",
        creator_id=0,
        question="Зайдут ли 4+ анона?",
        option_a="Да",
        option_b="Нет",
        created_at=t0,
        bet_close_at=t0 + 180.0,
        expires_at=t0 + 780.0,
        bet_sides={8101: "a", 8102: "b"},
        bet_amounts={8101: 100, 8102: 100},
    )
    bet_engine._active_markets[market.market_id] = market
    bet_engine._board_active_market["b"] = market.market_id

    # Single spammer floods 8 posts + mimicry + shadow + pre-close post -> still only 1 human author!
    for i in range(8):
        await _seed_post(db, 2000 + i, 9001, ts=t0 + 200.0 + i)
    await _seed_post(db, 2010, 770100005, ts=t0 + 220.0)  # mimicry
    await _seed_post(db, 2011, 9002, ts=t0 + 221.0, is_shadow=1)  # shadow
    await _seed_post(db, 2012, 9003, ts=t0 + 100.0)  # pre-close
    await _seed_post(db, 2013, 0, ts=t0 + 222.0)  # system

    with patch("post_processor.process_new_post", AsyncMock(return_value=1)):
        assert await bet_engine.evaluate_market_step("burst001", now=t0 + 260.0, bots=bot) is None
        assert market.phase == "locked"

        # Add 3 more distinct real humans -> total 4 -> resolves 'a' (Да)
        await _seed_post(db, 2020, 9004, ts=t0 + 270.0)
        await _seed_post(db, 2021, 9005, ts=t0 + 271.0)
        await _seed_post(db, 2022, 9006, ts=t0 + 272.0)
        summary = await bet_engine.evaluate_market_step("burst001", now=t0 + 280.0, bots=bot)

    assert summary is not None
    assert summary["winner_side"] == "a"
    assert summary["payouts"] == {8101: 180}
    assert summary["abu_burn"] == 20


@pytest.mark.asyncio
async def test_bet_hub_crosslinks_commission_honesty_and_news_board_guard(isolated_test_db):
    hub_text = bet_engine._format_hub_text("b", None)
    assert "остаток округления" in hub_text
    assert "/work" in hub_text
    assert "/pay" in hub_text

    kb = bet_engine._build_hub_keyboard(None)
    cbs = {btn.callback_data for row in kb.inline_keyboard for btn in row}
    assert {
        "bet:preset:even_odd",
        "bet:preset:double",
        "bet:preset:ai_roast",
        "bet:preset:post_burst",
        "court:info",
        "battle:hub",
        "work_main_hub",
        "casino_main_hub",
        "auc_page:1",
    }.issubset(cbs)

    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=7771)
    msg.text = "/bet"
    msg.reply = AsyncMock()
    msg.answer = AsyncMock()
    await bet_engine.cmd_bet(msg, board_id="news")
    msg.reply.assert_awaited_once()
    msg.answer.assert_not_awaited()
    assert not bet_engine._active_markets
