# -*- coding: utf-8 -*-
"""
tests/test_economy_audit_fixes.py — Regression tests for P0/P1 economy audit fixes:
1. Bank deposit post-lock rate downgrade (6%/2.5% -> 0.5%/day) & zero-principal accrual guard
2. is_isolated=1 multi-board / active-user wealth tax loophole fixes & orphan BankDeposits handling
3. bank_wealth_tax ledger records negative -round(bank_cut, 2) instead of 0
4. daily_digest excludes synthetic mimicry reactions (770100001..770199999),
   avoids awarding based_op and clown to the same anon when another candidate exists,
   and does NOT mint rewards when digest publication fails (is_published=0).
"""

from datetime import datetime, timezone
import json
import time
from unittest.mock import AsyncMock, MagicMock

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
import pytest

import common.database
import daily_digest
import whale_economy_engine

UTC = timezone.utc


async def _ensure_bank_deposits_table(db) -> None:
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS BankDeposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            board_id TEXT NOT NULL DEFAULT 'b',
            tier_id TEXT NOT NULL,
            principal REAL NOT NULL,
            daily_rate REAL NOT NULL,
            created_at REAL NOT NULL,
            locked_until REAL NOT NULL,
            last_accrual_at REAL NOT NULL,
            accrued_interest REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'active',
            withdrawn_at REAL,
            withdrawn_amount REAL DEFAULT 0.0
        )
        """
    )


@pytest.mark.asyncio
async def test_unlocked_term_deposits_downgrade_to_half_percent_and_zero_principal_no_accrual(isolated_test_db):
    """
    Unlocked mmm_abu (6%/d) and skuf (2.5%/d) deposits accrue at 0.5%/day in process_daily_wealth_tax,
    persist daily_rate=0.005, and principal=0 accrues 0 interest.
    Still-locked mmm_abu keeps its locked 6%/d rate.
    """
    db = isolated_test_db
    await _ensure_bank_deposits_table(db)
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', 'sex')")
    now = time.time()
    day = 86400.0

    # User 1: unlocked mmm_abu (locked 10d..9d ago, last accrual 1d ago -> 1 full post-lock day at 0.5%)
    u_mmm = 910101
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0.0, 50)", (u_mmm,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (1001, ?, 'b', 'mmm_abu', 100000.0, 0.06, ?, ?, ?, 0.0, 'active')
        """,
        (u_mmm, now - 10 * day, now - 9 * day, now - 1 * day),
    )

    # User 2: unlocked skuf straddling lock expiry (locked 5d..2d ago, last accrual 3d ago -> 1d@2.5% + 2d@0.5% = 3,500)
    u_skuf = 910102
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0.0, 50)", (u_skuf,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (1002, ?, 'b', 'skuf', 100000.0, 0.025, ?, ?, ?, 0.0, 'active')
        """,
        (u_skuf, now - 5 * day, now - 2 * day, now - 3 * day),
    )

    # User 3: principal=0.0 with accrued_interest=10000.0 and stale 6% rate -> must accrue 0.0 interest
    u_zero = 910103
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0.0, 50)", (u_zero,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (1003, ?, 'b', 'mmm_abu', 0.0, 0.06, ?, ?, ?, 10000.0, 'active')
        """,
        (u_zero, now - 10 * day, now - 9 * day, now - 5 * day),
    )

    # User 4: unlocked mmm_abu with broken locked_until=0.0 (<= created_at) -> must downgrade to 0.5%/day
    u_nolock = 910104
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0.0, 50)", (u_nolock,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (1004, ?, 'b', 'mmm_abu', 100000.0, 0.06, ?, 0.0, ?, 0.0, 'active')
        """,
        (u_nolock, now - 5 * day, now - 1 * day),
    )

    # User 5: still-locked mmm_abu (created 12h ago, locked until +12h) -> keeps 6%/d rate (3,000 for 12h)
    u_locked = 910105
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0.0, 50)", (u_locked,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (1005, ?, 'b', 'mmm_abu', 100000.0, 0.06, ?, ?, ?, 0.0, 'active')
        """,
        (u_locked, now - 0.5 * day, now + 0.5 * day, now - 0.5 * day),
    )

    # Tax on 100,000 deposit (idle 100h, <=500k so no surcharge): 1% * 0.5 discount = 500.0
    # Tax on 10,000 deposit: 0.3% * 0.5 discount = 15.0
    res = await whale_economy_engine.process_daily_wealth_tax(db)
    assert res["affected_users"] == 5

    async with db.execute("SELECT id, principal, accrued_interest, daily_rate FROM BankDeposits ORDER BY id") as cur:
        rows = {r[0]: (r[1], r[2], r[3]) for r in await cur.fetchall()}

    # 1001: 1 day @ 0.5% = 500 accrued, 500 tax deducted from principal -> (99500, 500, 0.005)
    assert rows[1001][0] == pytest.approx(99500.0, abs=0.5)
    assert rows[1001][1] == pytest.approx(500.0, abs=0.5)
    assert rows[1001][2] == pytest.approx(0.005, abs=1e-6)

    # 1002: 1d@2.5% + 2d@0.5% = 3500 accrued, 500 tax deducted from principal -> (99500, 3500, 0.005)
    assert rows[1002][0] == pytest.approx(99500.0, abs=0.5)
    assert rows[1002][1] == pytest.approx(3500.0, abs=0.5)
    assert rows[1002][2] == pytest.approx(0.005, abs=1e-6)

    # 1003: principal=0 -> 0 accrued interest, 15.0 tax taken from accrued_interest -> (0, 9985, 0.005)
    assert rows[1003][0] == 0.0
    assert rows[1003][1] == pytest.approx(9985.0, abs=0.01)
    assert rows[1003][2] == pytest.approx(0.005, abs=1e-6)

    # 1004: broken locked_until=0 -> 1 day @ 0.5% = 500 accrued, downgraded to 0.005
    assert rows[1004][0] == pytest.approx(99500.0, abs=0.5)
    assert rows[1004][1] == pytest.approx(500.0, abs=0.5)
    assert rows[1004][2] == pytest.approx(0.005, abs=1e-6)

    # 1005: still locked -> 0.5 day @ 6% = 3000 accrued, stays 0.06
    assert rows[1005][0] == pytest.approx(99500.0, abs=0.5)
    assert rows[1005][1] == pytest.approx(3000.0, abs=2.0)
    assert rows[1005][2] == pytest.approx(0.06, abs=1e-6)

    # Verify bank_wealth_tax ledger logs negative -round(bank_cut, 2) instead of 0
    async with db.execute(
        "SELECT user_id, amount FROM UserTransactions WHERE category = 'bank_wealth_tax'"
    ) as cur:
        tx_map = {r[0]: r[1] for r in await cur.fetchall()}

    assert tx_map[u_mmm] == pytest.approx(-500.0, abs=0.01)
    assert tx_map[u_skuf] == pytest.approx(-500.0, abs=0.01)
    assert tx_map[u_zero] == pytest.approx(-15.0, abs=0.01)
    assert tx_map[u_nolock] == pytest.approx(-500.0, abs=0.01)
    assert tx_map[u_locked] == pytest.approx(-500.0, abs=0.01)


@pytest.mark.asyncio
async def test_is_isolated_tax_loophole_and_orphan_bank_deposit(isolated_test_db):
    """
    Verifies:
    - Isolated only on /sex/ (not /b/) -> STILL taxed
    - Isolated on all boards, but posted <24h ago -> STILL taxed
    - Isolated on all boards, no recent post, but spent in UserTransactions <24h ago -> STILL taxed
    - Isolated on all boards, idle >=24h, only passive tax tx -> EXEMPT
    - Orphan BankDeposits row (missing from Users) -> taxed cleanly with negative ledger amount
    """
    db = isolated_test_db
    await _ensure_bank_deposits_table(db)
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', 'sex')")
    now = time.time()

    # 1. Partial isolation: /sex/=1, /b/=0
    u_partial = 920201
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 100000.0, 0)", (u_partial,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'sex', 0.0, 1)", (u_partial,))

    # 2. Full isolation, active poster (post 2h ago)
    u_active_post = 920202
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 100000.0, 1)", (u_active_post,))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (7001, 'b', 1, ?, '{}', ?)",
        (u_active_post, now - 7200),
    )

    # 3. Full isolation, old post (50h ago), but shop spend 3h ago
    u_active_spend = 920203
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 100000.0, 1)", (u_active_spend,))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (7002, 'b', 1, ?, '{}', ?)",
        (u_active_spend, now - 50 * 3600),
    )
    await common.database.record_user_transaction(db, u_active_spend, -5000.0, "shop", "Покупка в магазине", timestamp=int(now - 3 * 3600))

    # 4. Genuinely dormant isolated user (isolated on both boards, post 80h ago, only passive 'tax' tx 1h ago)
    u_dormant = 920204
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 100000.0, 1)", (u_dormant,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'sex', 0.0, 1)", (u_dormant,))
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (7003, 'b', 1, ?, '{}', ?)",
        (u_dormant, now - 80 * 3600),
    )
    await common.database.record_user_transaction(db, u_dormant, -100.0, "tax", "Старый налог", timestamp=int(now - 3600))

    # 5. Orphan BankDeposits user (no row in Users at all)
    u_orphan = 920205
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (2001, ?, 'b', 'sych', 100000.0, 0.005, ?, 0.0, ?, 0.0, 'active')
        """,
        (u_orphan, now, now),
    )

    res = await whale_economy_engine.process_daily_wealth_tax(db)
    taxed_ids = {d["user_id"] for d in res["details"]}

    assert u_partial in taxed_ids
    assert u_active_post in taxed_ids
    assert u_active_spend in taxed_ids
    assert u_orphan in taxed_ids
    assert u_dormant not in taxed_ids

    assert await common.database.get_user_global_balance(db, u_partial) == pytest.approx(99000.0, abs=0.01)
    assert await common.database.get_user_global_balance(db, u_active_post) == pytest.approx(99000.0, abs=0.01)
    assert await common.database.get_user_global_balance(db, u_active_spend) == pytest.approx(99000.0, abs=0.01)
    assert await common.database.get_user_global_balance(db, u_dormant) == pytest.approx(100000.0, abs=0.01)

    async with db.execute("SELECT principal FROM BankDeposits WHERE id = 2001") as cur:
        assert (await cur.fetchone())[0] == pytest.approx(99500.0, abs=0.5)
    async with db.execute(
        "SELECT amount FROM UserTransactions WHERE user_id = ? AND category = 'bank_wealth_tax'",
        (u_orphan,),
    ) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(-500.0, abs=0.01)


@pytest.mark.asyncio
async def test_daily_digest_excludes_synthetic_mimicry_and_splits_based_clown(isolated_test_db):
    """
    Synthetic mimicry reactions (770100001..770199999) are excluded from all counts and awards.
    When a second negative candidate exists, the same anon does not win both based_op and clown.
    """
    db = isolated_test_db
    target_date = "2026-12-20"
    start_ts = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
    end_ts = start_ts + 86400

    # Author 1001: 2 real likes + 3 real clowns, PLUS 5 synthetic mimicry likes (770100005, 770100123)
    p1 = {
        "text": "Спорный пост",
        "reactions": {
            "users": {
                "2001": ["👍", "🔥"],
                "2002": ["💩", "🤡", "🤮"],
                "770100005": ["❤️", "🔥", "👍"],
                "770100123": ["💯", "😂"],
            }
        },
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 1001, ?, 'Спорный пост', ?)",
        (json.dumps(p1), start_ts + 100),
    )

    # Author 1002: 1 real negative reaction (should win clown instead of duplicating 1001)
    p2 = {
        "text": "Второй кандидат",
        "reactions": {
            "users": {
                "2003": ["💩"],
                "770100045": ["🤔", "🤯", "😱"],
            }
        },
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 1002, ?, 'Второй кандидат', ?)",
        (json.dumps(p2), start_ts + 200),
    )

    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, end_ts, digest_date=target_date)

    # Deduplicated 1 vote per (user_id, bucket, post_num):
    # Author 1001: 2001 positive=1, 2002 negative=1; Author 1002: 2003 negative=1 -> total=3
    assert stats.total_reactions == 3
    assert stats.positive_reactions_total == 1
    assert stats.negative_reactions_total == 2
    assert stats.thinking_reactions_total == 0
    assert stats.based_op_id == 1001
    assert stats.based_op_reactions == 1
    assert stats.clown_id == 1002
    assert stats.clown_reactions == 1
    assert stats.sacred_pasta_post_num is None


@pytest.mark.asyncio
async def test_daily_digest_no_payout_when_unpublished_dead_channel(isolated_test_db):
    """
    When daily digest cannot be published (e.g. dead channel -1002940230858 or missing bot),
    ZERO rewards are minted and DailyDigestHistory has no paid row.
    Once publication succeeds, rewards are paid exactly once with is_published=True.
    """
    db = isolated_test_db
    target_date = "2026-12-21"
    start_ts = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()

    post_data = {
        "text": "Пост с реальными лайками",
        "reactions": {"users": {"8001": ["🔥", "👍"], "8002": ["🤔"]}},
    }
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 7001, ?, 'Пост с реальными лайками', ?)",
        (json.dumps(post_data), start_ts + 3600),
    )

    # 1. Missing bot -> publish_failed, 0 minted
    res_none = await daily_digest.run_daily_reaction_digest(
        db=db, bots=None, target_date_str=target_date, target_chat_id=-1002940230858
    )
    assert res_none["status"] == "publish_failed"
    assert res_none["published"] is False

    # 2. Dead channel TelegramForbiddenError -> publish_failed, 0 minted
    dead_bot = MagicMock()
    dead_bot.send_message = AsyncMock(
        side_effect=TelegramForbiddenError(
            method=SendMessage(chat_id=-1002940230858, text="x"),
            message="Forbidden: bot is not a member of the channel chat",
        )
    )
    res_dead = await daily_digest.run_daily_reaction_digest(
        db=db, bots={"b": dead_bot}, target_date_str=target_date, target_chat_id=-1002940230858
    )
    assert res_dead["status"] == "publish_failed"
    assert res_dead["published"] is False

    assert await common.database.get_user_global_balance(db, 7001) == 0.0
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE category = 'daily_digest_reward'") as cur:
        assert (await cur.fetchone())[0] == 0
    assert await common.database.get_daily_digest_record(db, target_date) is None

    # 3. Working bot -> published=True, rewards paid once, is_published=True
    live_bot = MagicMock()
    live_bot.send_message = AsyncMock(return_value=MagicMock())
    res_ok = await daily_digest.run_daily_reaction_digest(
        db=db, bots={"b": live_bot}, target_date_str=target_date, target_chat_id=-1001234567
    )
    assert res_ok["status"] == "awarded"
    assert res_ok["published"] is True
    assert await common.database.get_user_global_balance(db, 7001) == (
        daily_digest.BASED_OP_REWARD + daily_digest.SACRED_PASTA_REWARD
    )
    rec = await common.database.get_daily_digest_record(db, target_date)
    assert rec is not None and rec["is_published"] is True

    # 4. Repeat call -> already_completed, no double-pay or resend
    live_bot.send_message.reset_mock()
    res_repeat = await daily_digest.run_daily_reaction_digest(
        db=db, bots={"b": live_bot}, target_date_str=target_date, target_chat_id=-1001234567
    )
    assert res_repeat["status"] == "already_completed"
    live_bot.send_message.assert_not_awaited()
    assert await common.database.get_user_global_balance(db, 7001) == (
        daily_digest.BASED_OP_REWARD + daily_digest.SACRED_PASTA_REWARD
    )


@pytest.mark.asyncio
async def test_daily_digest_legacy_unpublished_record_resends_without_double_pay(isolated_test_db):
    """If a legacy DailyDigestHistory row exists with is_published=0, retry publishes without re-awarding."""
    db = isolated_test_db
    target_date = "2026-12-22"
    start_ts = datetime.strptime(target_date, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()

    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, text_content, timestamp) VALUES ('b', 7101, ?, 'Пост', ?)",
        (json.dumps({"text": "Пост", "reactions": {"users": {"8101": ["👍"]}}}), start_ts + 500),
    )
    stats = await daily_digest.collect_daily_reaction_stats(db, start_ts, start_ts + 86400, digest_date=target_date)
    await daily_digest.award_daily_digest_winners(db, stats, is_published=False)
    bal_before = await common.database.get_user_global_balance(db, 7101)
    assert bal_before == daily_digest.BASED_OP_REWARD

    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=MagicMock())
    res = await daily_digest.run_daily_reaction_digest(
        db=db, bots={"b": bot}, target_date_str=target_date, target_chat_id=-1001234567
    )
    assert res["status"] == "already_awarded"
    assert res["published"] is True
    bot.send_message.assert_awaited_once()
    assert await common.database.get_user_global_balance(db, 7101) == bal_before
    rec = await common.database.get_daily_digest_record(db, target_date)
    assert rec is not None and rec["is_published"] is True
