# -*- coding: utf-8 -*-
"""Wave 14 tests for block_rain_engine.py (Departed Anon Money Rain)."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError

import block_rain_engine as br
from common.anon_identity import get_anon_id
import shared_state
from broadcaster import MessageBroadcaster
from common.board_config import BOARD_CONFIG


async def _seed_board(db, board_id: str) -> None:
    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)",
        (board_id, f"/{board_id}/"),
    )


async def _seed_user(
    db,
    user_id: int,
    board_id: str = "b",
    *,
    status: str = "active",
    balance: float = 0.0,
    is_isolated: int = 0,
) -> None:
    await _seed_board(db, board_id)
    await db.execute(
        """
        INSERT OR REPLACE INTO Users (user_id, board_id, status, balance, is_isolated)
        VALUES (?, ?, ?, ?, ?)
        """,
        (user_id, board_id, status, balance, is_isolated),
    )


async def _seed_post(
    db,
    author_id: int,
    board_id: str = "b",
    *,
    timestamp: float,
    is_shadow: int = 0,
) -> None:
    await _seed_board(db, board_id)
    await db.execute(
        """
        INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow)
        VALUES (?, ?, '{"text":"hi"}', ?, ?)
        """,
        (board_id, author_id, timestamp, is_shadow),
    )


async def _get_balance(db, user_id: int, board_id: str = "b") -> float:
    async with db.execute(
        "SELECT COALESCE(balance, 0.0) FROM Users WHERE user_id = ? AND board_id = ?",
        (user_id, board_id),
    ) as cur:
        row = await cur.fetchone()
    return float(row[0]) if row else 0.0


async def _get_abu_fund(db) -> float:
    async with db.execute("SELECT value FROM GlobalStats WHERE key = 'abu_yacht_fund'") as cur:
        row = await cur.fetchone()
    return float(row[0]) if row else 0.0


async def _seed_active_winners(db, winner_ids: list[int], now_ts: float, board_id: str = "b", isolated_ids: set[int] | None = None) -> None:
    iso_set = isolated_ids or set()
    for uid in winner_ids:
        await _seed_user(db, uid, board_id, status="active", balance=10.0, is_isolated=1 if uid in iso_set else 0)
        await _seed_post(db, uid, board_id, timestamp=now_ts - 3600)


@pytest.mark.asyncio
async def test_normal_leaver_splits_evenly_and_announces(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400001
    winner_ids = [500001, 500002, 500003, 500004, 500005]

    await _seed_user(db, leaver_id, "b", status="blocked", balance=5000.0)
    await _seed_post(db, leaver_id, "b", timestamp=now_ts - 86400)
    await _seed_active_winners(db, winner_ids, now_ts)
    await db.commit()

    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock(return_value=None)

    with (
        patch("common.db_pool.get_pool", return_value=db),
        patch("common.config.ADMIN_IDS", set()),
    ):
        res = await br.execute_block_rain(leaver_id, "b", db=db, bot_instance=mock_bot, now_ts=now_ts)

    assert res is not None
    assert res["status"] == "success"
    assert res["wallet_total"] == 5000.0
    assert res["burn"] == 0.0
    assert len(res["winners"]) == 5
    assert await _get_balance(db, leaver_id) == 0.0
    for wid in winner_ids:
        assert await _get_balance(db, wid) == 1010.0

    # Transactions balanced
    async with db.execute(
        "SELECT user_id, amount, category FROM UserTransactions ORDER BY category, user_id"
    ) as cur:
        txs = await cur.fetchall()
    tx_out = [r for r in txs if r[2] == "block_rain_out"]
    tx_in = [r for r in txs if r[2] == "block_rain_in"]
    assert len(tx_out) == 1 and tx_out[0][0] == leaver_id and tx_out[0][1] == -5000.0
    assert len(tx_in) == 5 and sum(r[1] for r in tx_in) == 5000.0

    # Announcement contains leaver tag, no raw IDs, post created in Posts
    assert get_anon_id(leaver_id) in res["announcement_text"]
    assert str(leaver_id) not in res["announcement_text"]
    assert "1,000 ₪" in res["announcement_text"]
    assert res["post_num"] is not None
    assert res["dms_sent"] == 5
    for call in mock_bot.send_message.call_args_list:
        assert call.kwargs.get("disable_notification") is True
        assert str(leaver_id) not in call.kwargs.get("text", "")

    # Cooldown persisted in GlobalStats['block_rain_last_ts']
    async with db.execute("SELECT value FROM GlobalStats WHERE key = 'block_rain_last_ts'") as cur:
        row = await cur.fetchone()
    assert row is not None and abs(float(row[0]) - now_ts) < 1e-3


@pytest.mark.asyncio
async def test_whale_leaver_burns_10_percent_to_abu_fund(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400010
    winner_ids = [500011, 500012, 500013, 500014, 500015]

    await _seed_user(db, leaver_id, "b", status="blocked", balance=200_000.0)
    await _seed_post(db, leaver_id, "b", timestamp=now_ts - 7200)
    await _seed_active_winners(db, winner_ids, now_ts)
    await db.commit()

    with (
        patch("common.db_pool.get_pool", return_value=db),
        patch("common.config.ADMIN_IDS", set()),
    ):
        res = await br.execute_block_rain(leaver_id, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)

    assert res is not None
    assert res["burn"] == 20_000.0
    assert res["pool"] == 180_000.0
    assert await _get_abu_fund(db) == 20_000.0
    assert await _get_balance(db, leaver_id) == 0.0
    for wid in winner_ids:
        assert await _get_balance(db, wid) == 36_010.0
    assert "20,000 ₪" in res["announcement_text"]
    assert "Анти-инфляция" in res["announcement_text"]


@pytest.mark.asyncio
async def test_dust_leaver_skipped(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    await _seed_user(db, 400020, "b", status="blocked", balance=500.0)
    await _seed_post(db, 400020, "b", timestamp=now_ts - 1000)
    await _seed_active_winners(db, [500021], now_ts)
    await db.commit()

    with patch("common.config.ADMIN_IDS", set()):
        res = await br.execute_block_rain(400020, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)

    assert res is None
    assert await _get_balance(db, 400020) == 500.0


@pytest.mark.asyncio
async def test_isolated_leaver_and_winner_are_masked(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400030
    iso_winner = 500031
    pub_winners = [500032, 500033, 500034, 500035]

    await _seed_user(db, leaver_id, "b", status="blocked", balance=5000.0, is_isolated=1)
    await _seed_post(db, leaver_id, "b", timestamp=now_ts - 500)
    await _seed_active_winners(db, [iso_winner] + pub_winners, now_ts, isolated_ids={iso_winner})
    await db.commit()

    with patch("common.config.ADMIN_IDS", set()):
        res = await br.execute_block_rain(leaver_id, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)

    assert res is not None
    text = res["announcement_text"]
    assert get_anon_id(leaver_id) not in text
    assert get_anon_id(iso_winner) not in text
    assert "+1 анон(а)" in text
    assert str(leaver_id) not in text
    assert str(iso_winner) not in text
    for uid in pub_winners:
        assert f"[{get_anon_id(uid)}]" in text
        assert str(uid) not in text


@pytest.mark.asyncio
async def test_banned_and_admin_leavers_skipped(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    await _seed_user(db, 400040, "b", status="blocked", balance=5000.0)
    await _seed_user(db, 400040, "a", status="banned", balance=0.0)
    await _seed_post(db, 400040, "b", timestamp=now_ts - 500)

    await _seed_user(db, 400041, "b", status="blocked", balance=5000.0)
    await _seed_post(db, 400041, "b", timestamp=now_ts - 500)

    await _seed_active_winners(db, [500041, 500042], now_ts)
    await db.commit()

    with patch("common.config.ADMIN_IDS", {400041}):
        res_banned = await br.execute_block_rain(400040, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)
        res_admin = await br.execute_block_rain(400041, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)

    assert res_banned is None
    assert res_admin is None
    assert await _get_balance(db, 400040) == 5000.0
    assert await _get_balance(db, 400041) == 5000.0


@pytest.mark.asyncio
async def test_blocking_news_only_while_active_on_b_skipped(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400050
    await _seed_user(db, leaver_id, "news", status="blocked", balance=1000.0)
    await _seed_user(db, leaver_id, "b", status="active", balance=9000.0)
    await _seed_post(db, leaver_id, "news", timestamp=now_ts - 500)
    await _seed_active_winners(db, [500051, 500052], now_ts, board_id="news")
    await db.commit()

    with patch("common.config.ADMIN_IDS", set()):
        res = await br.execute_block_rain(leaver_id, "news", db=db, now_ts=now_ts, announce=False, send_dms=False)

    assert res is None
    assert await _get_balance(db, leaver_id, "news") == 1000.0
    assert await _get_balance(db, leaver_id, "b") == 9000.0


@pytest.mark.asyncio
async def test_blocking_b_while_active_on_other_board_skipped(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400051
    await _seed_user(db, leaver_id, "b", status="blocked", balance=5000.0)
    await _seed_user(db, leaver_id, "sex", status="active", balance=9000.0)
    await _seed_post(db, leaver_id, "b", timestamp=now_ts - 500)
    await _seed_active_winners(db, [500053, 500054], now_ts, board_id="b")
    await db.commit()

    with patch("common.config.ADMIN_IDS", set()):
        res = await br.execute_block_rain(leaver_id, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)

    assert res is None
    assert await _get_balance(db, leaver_id, "b") == 5000.0
    assert await _get_balance(db, leaver_id, "sex") == 9000.0


@pytest.mark.asyncio
async def test_startup_burst_respects_300s_cooldown(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leavers = [400061, 400062, 400063, 400064, 400065]
    for lid in leavers:
        await _seed_user(db, lid, "b", status="blocked", balance=5000.0)
        await _seed_post(db, lid, "b", timestamp=now_ts - 1000)
    await _seed_active_winners(db, [500061, 500062, 500063, 500064, 500065], now_ts)
    await db.commit()

    with patch("common.config.ADMIN_IDS", set()):
        fired = await br.process_block_rain_candidates(
            leavers, "b", db=db, now_ts=now_ts, announce=False, send_dms=False
        )
        # Second call inside 300s window must not fire either
        second = await br.execute_block_rain(
            leavers[1], "b", db=db, now_ts=now_ts + 120.0, announce=False, send_dms=False
        )
        # After 301s cooldown, next wealthy leaver can fire
        third = await br.execute_block_rain(
            leavers[1], "b", db=db, now_ts=now_ts + 301.0, announce=False, send_dms=False
        )

    assert len(fired) == 1
    assert second is None
    assert third is not None
    assert await _get_balance(db, leavers[0]) == 0.0
    assert await _get_balance(db, leavers[1]) == 0.0
    assert await _get_balance(db, leavers[2]) == 5000.0


@pytest.mark.asyncio
async def test_double_invocation_same_leaver_is_idempotent(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400070
    await _seed_user(db, leaver_id, "b", status="blocked", balance=5000.0)
    await _seed_post(db, leaver_id, "b", timestamp=now_ts - 1000)
    await _seed_active_winners(db, [500071, 500072, 500073, 500074, 500075], now_ts)
    await db.commit()

    with patch("common.config.ADMIN_IDS", set()):
        first = await br.execute_block_rain(leaver_id, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)
        second = await br.execute_block_rain(leaver_id, "b", db=db, now_ts=now_ts + 1000.0, announce=False, send_dms=False)

    assert first is not None
    assert second is None
    assert await _get_balance(db, leaver_id) == 0.0


@pytest.mark.asyncio
async def test_zero_active_winners_keeps_wallet_untouched(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400080
    await _seed_user(db, leaver_id, "b", status="blocked", balance=5000.0)
    await _seed_post(db, leaver_id, "b", timestamp=now_ts - 1000)
    # Only stale poster (10 days ago) and shadow-muted poster
    await _seed_user(db, 500081, "b", status="active", balance=10.0)
    await _seed_post(db, 500081, "b", timestamp=now_ts - 10 * 86400)
    await _seed_user(db, 500082, "b", status="active", balance=10.0)
    await _seed_post(db, 500082, "b", timestamp=now_ts - 100, is_shadow=1)
    await db.commit()

    with patch("common.config.ADMIN_IDS", set()):
        res = await br.execute_block_rain(leaver_id, "b", db=db, now_ts=now_ts, announce=False, send_dms=False)

    assert res is None
    assert await _get_balance(db, leaver_id) == 5000.0


@pytest.mark.asyncio
async def test_remainder_and_dm_forbidden_handled_cleanly(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    leaver_id = 400090
    winner_ids = [500091, 500092, 500093, 500094, 500095]
    await _seed_user(db, leaver_id, "b", status="blocked", balance=1003.50)
    await _seed_post(db, leaver_id, "b", timestamp=now_ts - 500)
    await _seed_active_winners(db, winner_ids, now_ts)
    await db.commit()

    mock_bot = AsyncMock()
    mock_bot.send_message = AsyncMock(
        side_effect=TelegramForbiddenError(method=AsyncMock(), message="bot was blocked by the user")
    )

    with patch("common.config.ADMIN_IDS", set()):
        res = await br.execute_block_rain(
            leaver_id, "b", db=db, bot_instance=mock_bot, now_ts=now_ts, announce=False, send_dms=True
        )

    assert res is not None
    shares = [w["share"] for w in res["winners"]]
    assert round(sum(shares) + res["burn"], 2) == 1003.50
    assert res["dms_sent"] == 0


@pytest.mark.asyncio
async def test_broadcaster_hooks_block_rain_after_db_deactivate():
    board_token = BOARD_CONFIG.get("b", {}).get("token", "dummy_b_token")
    bot = AsyncMock()
    bot.token = board_token
    shared_state.board_data["b"] = {
        "users": {"active": set(range(1, 200)), "banned": set()},
        "user_settings": {},
        "user_state": {},
    }
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients=set(range(1, 200)),
        content={"type": "text", "text": "hello"},
    )
    bc = MessageBroadcaster(cfg)
    bc.blocked_users = {10, 20}

    with (
        patch("common.database.deactivate_users_from_board_batch", new_callable=AsyncMock) as mock_deactivate,
        patch("block_rain_engine.schedule_block_rain_for_users") as mock_schedule,
    ):
        await bc._remove_blocked_users()
        mock_deactivate.assert_awaited_once()
        mock_schedule.assert_called_once()
        args, kwargs = mock_schedule.call_args
        assert set(args[0]) == {10, 20}
        assert args[1] == "b"
        assert kwargs.get("bot_instance") is bot


@pytest.mark.asyncio
async def test_broadcaster_hook_exception_does_not_break_removal():
    board_token = BOARD_CONFIG.get("b", {}).get("token", "dummy_b_token")
    bot = AsyncMock()
    bot.token = board_token
    shared_state.board_data["b"] = {
        "users": {"active": set(range(1, 200)), "banned": set()},
        "user_settings": {},
        "user_state": {},
    }
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients=set(range(1, 200)),
        content={"type": "text", "text": "hello"},
    )
    bc = MessageBroadcaster(cfg)
    bc.blocked_users = {11}

    with (
        patch("common.database.deactivate_users_from_board_batch", new_callable=AsyncMock) as mock_deactivate,
        patch("block_rain_engine.schedule_block_rain_for_users", side_effect=RuntimeError("boom")),
    ):
        await bc._remove_blocked_users()
        mock_deactivate.assert_awaited_once()
        assert 11 not in shared_state.board_data["b"]["users"]["active"]


def test_split_math_whale_boundary_and_exact_sum():
    burn_100k, pool_100k, shares_100k = br.compute_block_rain_split(100_000.0, 5)
    assert burn_100k == 0.0 and pool_100k == 100_000.0
    assert sum(shares_100k) == 100_000.0

    burn_over, pool_over, shares_over = br.compute_block_rain_split(100_000.01, 5)
    assert burn_over == 10_000.0
    assert round(sum(shares_over) + burn_over, 2) == 100_000.01
    assert round(sum(shares_over), 2) == pool_over
