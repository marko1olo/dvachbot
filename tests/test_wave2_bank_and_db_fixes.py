# -*- coding: utf-8 -*-
"""
tests/test_wave2_bank_and_db_fixes.py — Focused regression tests for Wave 2 Worker 3 fixes:
1. bank_engine.calculate_deposit_state: locked_until <= created_at downgrades skuf/mmm_abu to sych (0.5%/d)
2. bank_engine.execute_abu_bank_haircut: locked_until + calculate_deposit_state + skips principal <= 0 shells
3. bank_engine.cb_bank_do_deposit: negative/zero/nan/inf vs legacy preset empty-wallet message
4. bank_engine withdraw callbacks: call check_and_release_sentence_served for 5★ served sentences
5. BankDeposits depletion -> status='closed', preserve leftover accrued_interest, block 0.0 bank_wealth_tax tx
6. common.database.clean_stale_mirror_queue: default max_attempts=5 removes rescheduled exhausted rows
7. common.db_pool.run_wal_checkpoint & common.database._passive_wal_checkpoint: serialization, cursor close, interrupt on timeout
8. market_engine.expire_stale_market_listings: atomic return + no double-restore dupe + non-destructive expiry
"""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest
from aiogram import types

import bank_engine
import common.database
import common.db_pool
import market_engine
import whale_economy_engine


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


async def _ensure_mirror_tables(db) -> None:
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS FileMirrors (
            file_id TEXT NOT NULL,
            mirror_type TEXT NOT NULL,
            url TEXT NOT NULL,
            PRIMARY KEY (file_id, mirror_type)
        )
        """
    )
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS MirrorQueue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT NOT NULL,
            mirror_type TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_run_at REAL NOT NULL
        )
        """
    )


def test_calculate_deposit_state_downgrades_when_locked_until_le_created_at():
    """Promo tiers skuf/mmm_abu with broken locked_until <= created_at must downgrade to 0.5%/d."""
    now = 1_800_000_000.0
    day = 86400.0

    for tier_id, raw_rate, locked_until in (
        ("mmm_abu", 0.06, 0.0),
        ("skuf", 0.025, now - 10 * day),
        ("скуф", 0.025, now - 10 * day),
    ):
        state = bank_engine.calculate_deposit_state(
            {
                "id": 1,
                "user_id": 100,
                "tier_id": tier_id,
                "principal": 100_000.0,
                "daily_rate": raw_rate,
                "created_at": now - 10 * day,
                "locked_until": locked_until,
                "last_accrual_at": now - 2 * day,
                "accrued_interest": 0.0,
            },
            current_ts=now,
        )
        assert state["is_locked"] is False
        assert state["daily_rate"] == pytest.approx(0.005, abs=1e-6)
        assert state["accrued_interest"] == pytest.approx(1000.0, abs=0.5)


@pytest.mark.asyncio
async def test_execute_abu_bank_haircut_uses_deposit_state_and_skips_zero_principal(isolated_test_db):
    """Haircut downgrades expired promo deposits via calculate_deposit_state and skips principal<=0 shells."""
    db = isolated_test_db
    await _ensure_bank_deposits_table(db)
    now = time.time()
    day = 86400.0

    u_shell = 710101
    u_mmm = 710102
    u_nolock = 710103
    for uid in (u_shell, u_mmm, u_nolock):
        await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0.0, '{}')", (uid,))

    # 1. Shell with principal=0.0 and accrued_interest=600,000 -> shaved by total_value (600,000 * 0.40 = 240,000)
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (5001, ?, 'b', 'mmm_abu', 0.0, 0.06, ?, ?, ?, 600000.0, 'active')
        """,
        (u_shell, now - 10 * day, now - 9 * day, now - 2 * day),
    )

    shell_res = await bank_engine.execute_abu_bank_haircut(db, haircut_pct=0.40, threshold=500_000.0, dry_run=False)
    assert shell_res["status"] == "success"
    assert shell_res["affected_deposits_count"] == 1
    assert shell_res["total_confiscated"] == pytest.approx(240_000.0, abs=0.01)
    async with db.execute("SELECT principal, accrued_interest, daily_rate FROM BankDeposits WHERE id = 5001") as cur:
        s_p, s_a, s_r = await cur.fetchone()
    assert s_p == pytest.approx(0.0, abs=0.01)
    assert s_a == pytest.approx(360_000.0, abs=0.01)
    assert s_r == pytest.approx(0.0, abs=1e-6)  # principal=0 -> accrual rate halted at 0.0
    async with db.execute("SELECT COUNT(*) FROM UserTransactions WHERE user_id = ? AND category = 'bank_haircut'", (u_shell,)) as cur:
        assert (await cur.fetchone())[0] == 1

    # Expired mmm_abu (locked 10d..9d ago, last accrual 2d ago -> 2d @ 0.5% = 10,000, NOT 120,000)
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (5002, ?, 'b', 'mmm_abu', 1000000.0, 0.06, ?, ?, ?, 0.0, 'active')
        """,
        (u_mmm, now - 10 * day, now - 9 * day, now - 2 * day),
    )
    # Broken locked_until=0.0 mmm_abu -> 1d @ 0.5% = 3,000, NOT 36,000
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (5003, ?, 'b', 'mmm_abu', 600000.0, 0.06, ?, 0.0, ?, 0.0, 'active')
        """,
        (u_nolock, now - 5 * day, now - 1 * day),
    )

    res = await bank_engine.execute_abu_bank_haircut(db, haircut_pct=0.40, threshold=500_000.0, dry_run=False)
    assert res["status"] == "success"
    assert res["affected_deposits_count"] == 2
    # 5002: (1,000,000 + 10,000) * 0.40 = 404,000 (from principal -> 596,000, accrued stays 10,000)
    # 5003: (600,000 + 3,000) * 0.40 = 241,200 (from principal -> 358,800, accrued stays 3,000)
    assert res["total_confiscated"] == pytest.approx(645_200.0, abs=10.0)

    async with db.execute("SELECT id, principal, accrued_interest, daily_rate FROM BankDeposits WHERE id IN (5002, 5003) ORDER BY id") as cur:
        rows = {r[0]: r[1:] for r in await cur.fetchall()}

    assert rows[5002][0] == pytest.approx(596_000.0, abs=5.0)
    assert rows[5002][1] == pytest.approx(10_000.0, abs=5.0)
    assert rows[5002][2] == pytest.approx(0.005, abs=1e-6)

    assert rows[5003][0] == pytest.approx(358_800.0, abs=5.0)
    assert rows[5003][1] == pytest.approx(3_000.0, abs=5.0)
    assert rows[5003][2] == pytest.approx(0.005, abs=1e-6)


@pytest.mark.asyncio
async def test_cb_bank_do_deposit_legacy_preset_zero_balance_message(isolated_test_db):
    """Legacy bank_dep_sych_all with 0 wallet reports empty wallet; negative/zero literals report positive-number error."""
    user_id = 710201
    await isolated_test_db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 0.0)", (user_id,))

    cb_all = AsyncMock(spec=types.CallbackQuery)
    cb_all.from_user = MagicMock(id=user_id)
    cb_all.data = "bank_dep_sych_all"
    cb_all.answer = AsyncMock()
    await bank_engine.cb_bank_do_deposit(cb_all, board_id="b")
    msg_all = cb_all.answer.call_args[0][0]
    assert "0 ₪" in msg_all

    cb_neg = AsyncMock(spec=types.CallbackQuery)
    cb_neg.from_user = MagicMock(id=user_id)
    cb_neg.data = "bank_do_deposit:sych:-50"
    cb_neg.answer = AsyncMock()
    await bank_engine.cb_bank_do_deposit(cb_neg, board_id="b")
    msg_neg = cb_neg.answer.call_args[0][0]
    assert "положительным числом" in msg_neg.lower()


@pytest.mark.asyncio
async def test_bank_withdraw_callbacks_release_served_sentence(isolated_test_db):
    """All 4 withdraw callbacks must invoke check_and_release_sentence_served alongside apply_wanted_decay."""
    db = isolated_test_db
    await _ensure_bank_deposits_table(db)
    user_id = 710301
    now = time.time()
    ai_5star = {"wanted_stars": 5, "sentence_until": now - 60}
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0.0, ?)",
        (user_id, json.dumps(ai_5star)),
    )
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (6001, ?, 'b', 'sych', 1000.0, 0.005, ?, ?, ?, 0.0, 'active')
        """,
        (user_id, now - 3600, now - 3600, now - 3600),
    )

    def _make_cb(data: str):
        cb = AsyncMock(spec=types.CallbackQuery)
        cb.from_user = MagicMock(id=user_id)
        cb.data = data
        cb.answer = AsyncMock()
        cb.message = AsyncMock()
        cb.message.chat = MagicMock(id=user_id)
        cb.message.edit_text = AsyncMock()
        cb.message.answer = AsyncMock()
        return cb

    release_mock = AsyncMock(return_value=True)
    with patch("criminal_syndicate_engine.check_and_release_sentence_served", release_mock), \
         patch("common.bot_helpers._get_user_active_items", AsyncMock(side_effect=[dict(ai_5star), {"wanted_stars": 0}] * 4)), \
         patch("bank_engine._render_bank_view", AsyncMock()):
        await bank_engine.cb_bank_withdraw_menu(_make_cb("bank_withdraw_menu"), board_id="b", original_user_id=user_id)
        await bank_engine.cb_bank_withdraw_all_ready(_make_cb("bank_withdraw_all_ready"), board_id="b", original_user_id=user_id)
        await bank_engine.cb_bank_withdraw_sel(_make_cb("bank_withdraw_sel:6001"), board_id="b", original_user_id=user_id)
        await bank_engine.cb_bank_withdraw_confirm(_make_cb("bank_withdraw_confirm:6001"), board_id="b", original_user_id=user_id)

    assert release_mock.await_count >= 4


@pytest.mark.asyncio
async def test_wealth_tax_and_raid_close_depleted_deposits_and_reject_zero_tx(isolated_test_db):
    """Depleted deposits become status='closed', leftover accrued_interest stays active, and 0.0 bank_wealth_tax tx is blocked."""
    db = isolated_test_db
    await _ensure_bank_deposits_table(db)
    now = time.time()

    # 0.0 bank_wealth_tax must NOT be inserted
    tx_id = await common.database.record_user_transaction(db, 710400, 0.0, "bank_wealth_tax", "zero row")
    assert tx_id is None

    # 1. apply_daily_wealth_tax: deposit 7001 fully wiped by tax (accrued_interest=1.0 drained before 7009; MarketListings excluded)
    u_app = 710401
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 0.0)", (u_app,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (7001, ?, 'b', 'sych', 0.0, 0.005, ?, 0.0, ?, 1.0, 'active')
        """,
        (u_app, now, now),
    )
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (7002, ?, 'b', 'sych', 0.0, 0.005, ?, 0.0, ?, 0.0, 'active')
        """,
        (u_app, now, now),
    )
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (7009, ?, 'b', 'sych', 0.0, 0.005, ?, 0.0, ?, 500000.0, 'active')
        """,
        (u_app, now, now),
    )
    await db.execute(
        """
        INSERT INTO MarketListings (seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at)
        VALUES (?, 'b', 'knife', 'weapon', 'Knife', '{}', 6000.0, 'active', ?)
        """,
        (u_app, now),
    )
    await common.database.apply_daily_wealth_tax(db, current_ts=now)
    async with db.execute("SELECT id, status, principal, accrued_interest FROM BankDeposits WHERE id IN (7001, 7002) ORDER BY id") as cur:
        rows = {r[0]: r[1:] for r in await cur.fetchall()}
    assert rows[7001] == ("closed", 0.0, 0.0)
    assert rows[7002] == ("closed", 0.0, 0.0)

    # 2. process_daily_wealth_tax: principal=0 with large accrued_interest=10000 stays active and keeps interest
    u_proc = 710402
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 0.0)", (u_proc,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (7003, ?, 'b', 'sych', 0.0, 0.005, ?, 0.0, ?, 10000.0, 'active')
        """,
        (u_proc, now, now),
    )
    await whale_economy_engine.process_daily_wealth_tax(db)
    async with db.execute("SELECT status, principal, accrued_interest FROM BankDeposits WHERE id = 7003") as cur:
        status, princ, accr = await cur.fetchone()
    assert status == "active"
    assert princ == 0.0
    assert accr > 9900.0

    # 3. execute_oligarch_raid: total=10,000 -> raid takes 1,000; 7005 (principal=100) fully drained -> 'closed',
    #    7004 (principal=0, accrued=9,900) pays remaining 900 -> stays 'active' with 9,000 accrued_interest.
    oligarch = 710410
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0.0, 50)", (oligarch,))
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (7004, ?, 'b', 'sych', 0.0, 0.005, ?, 0.0, ?, 9900.0, 'active')
        """,
        (oligarch, now, now),
    )
    await db.execute(
        """
        INSERT INTO BankDeposits (id, user_id, board_id, tier_id, principal, daily_rate, created_at, locked_until, last_accrual_at, accrued_interest, status)
        VALUES (7005, ?, 'b', 'sych', 100.0, 0.005, ?, 0.0, ?, 0.0, 'active')
        """,
        (oligarch, now, now),
    )
    workers = [710420 + i for i in range(5)]
    for wid in workers:
        await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 100.0, 30)", (wid,))
    raid_res = await whale_economy_engine.execute_oligarch_raid(db, workers, target_id=oligarch, board_id="b")
    assert raid_res["ok"] is True
    async with db.execute("SELECT status, principal, accrued_interest FROM BankDeposits WHERE id = 7005") as cur:
        assert (await cur.fetchone()) == ("closed", 0.0, 0.0)
    async with db.execute("SELECT status, principal, accrued_interest FROM BankDeposits WHERE id = 7004") as cur:
        st4, pr4, acc4 = await cur.fetchone()
    assert st4 == "active"
    assert pr4 == 0.0
    assert acc4 == pytest.approx(9000.0, abs=0.5)


@pytest.mark.asyncio
async def test_clean_stale_mirror_queue_default_max_attempts_5(isolated_test_db):
    """Default clean_stale_mirror_queue deletes attempts >= 5 even if next_run_at is rescheduled +1h ahead."""
    db = isolated_test_db
    await _ensure_mirror_tables(db)
    future = time.time() + 3600.0

    await db.execute("INSERT INTO MirrorQueue (file_id, mirror_type, attempts, next_run_at) VALUES ('f_keep', 'catbox', 4, ?)", (future,))
    await db.execute("INSERT INTO MirrorQueue (file_id, mirror_type, attempts, next_run_at) VALUES ('f_drop5', 'catbox', 5, ?)", (future,))
    await db.execute("INSERT INTO MirrorQueue (file_id, mirror_type, attempts, next_run_at) VALUES ('f_drop6', 'catbox', 6, ?)", (future,))

    deleted = await common.database.clean_stale_mirror_queue()
    assert deleted == 2

    async with db.execute("SELECT file_id FROM MirrorQueue") as cur:
        remaining = [r[0] for r in await cur.fetchall()]
    assert remaining == ["f_keep"]


@pytest.mark.asyncio
async def test_wal_checkpoint_serialization_skip_and_interrupt(tmp_path):
    """Overlapping passive checkpoints skip immediately; timeouts call interrupt() and release locks cleanly."""
    db_path = str(tmp_path / "wal_ckpt.db")
    conn = await aiosqlite.connect(db_path, isolation_level=None)
    await conn.execute("PRAGMA journal_mode=WAL;")
    await conn.execute("CREATE TABLE t (x INT);")
    await conn.execute("INSERT INTO t VALUES (1);")

    try:
        # 1. Busy checkpoint lock causes skip_if_busy to return immediately
        ckpt_lock = common.db_pool._get_wal_checkpoint_lock()
        await ckpt_lock.acquire()
        try:
            ok, row = await common.db_pool.run_wal_checkpoint(conn, mode="PASSIVE", timeout=1.0, skip_if_busy=True)
            assert ok is False
            assert row is None
        finally:
            ckpt_lock.release()

        # 2. Real PASSIVE checkpoint succeeds and closes cursor cleanly
        ok, row = await common.db_pool.run_wal_checkpoint(conn, mode="PASSIVE", timeout=2.0, skip_if_busy=True)
        assert ok is True
        assert row is not None
        await conn.execute("INSERT INTO t VALUES (2);")

        # 3. Timeout triggers interrupt() on underlying sqlite connection and does not leak locks
        mock_conn = MagicMock()
        raw_conn = MagicMock()
        raw_conn.interrupt = MagicMock()
        mock_conn._conn = raw_conn

        class _HangCtx:
            async def __aenter__(self):
                await asyncio.sleep(5.0)
                return MagicMock()

            async def __aexit__(self, *args):
                pass

        mock_conn.execute = MagicMock(return_value=_HangCtx())
        ok_to, _ = await common.db_pool.run_wal_checkpoint(mock_conn, mode="PASSIVE", timeout=0.05, skip_if_busy=True)
        assert ok_to is False
        raw_conn.interrupt.assert_called_once()
        assert not common.db_pool._get_wal_checkpoint_lock().locked()
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_expire_stale_market_listings_returns_unexpired_without_dupe(isolated_test_db):
    """expire_stale_market_listings restores live items with status='expired_returned' and marks expired timed items 'expired'."""
    db = isolated_test_db
    await market_engine.ensure_market_schema(db)
    now = 1_800_000_000.0
    seller = 710601

    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0.0, '{}')", (seller,))

    # 1. Stale permanent weapon (40 days old) -> returned, status='expired_returned', cannot cancel twice
    await db.execute(
        """
        INSERT INTO MarketListings (id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at)
        VALUES (8001, ?, 'b', 'knife', 'weapon', 'Заточка', ?, 500.0, 'active', ?)
        """,
        (seller, json.dumps({"canonical_id": "knife"}), now - 40 * 86400),
    )
    # 2. Stale timed clothing already expired (40 days old, expires_at 10 days ago) -> status='expired', NOT restored
    await db.execute(
        """
        INSERT INTO MarketListings (id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at)
        VALUES (8002, ?, 'b', 'hat_cap', 'clothing', 'Кепка', ?, 200.0, 'active', ?)
        """,
        (seller, json.dumps({"expires_at": now - 10 * 86400}), now - 40 * 86400),
    )
    # 3. Fresh active listing (5 days old) -> untouched
    await db.execute(
        """
        INSERT INTO MarketListings (id, seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at)
        VALUES (8003, ?, 'b', 'lootbox_trash', 'lootbox', 'Кейс', ?, 100.0, 'active', ?)
        """,
        (seller, json.dumps({"canonical_id": "lootbox_trash", "count": 1}), now - 5 * 86400),
    )

    res = await market_engine.expire_stale_market_listings(db, ttl_days=30, current_ts=now)
    assert res["processed"] == 2
    assert res["returned"] == 1
    assert res["expired_items"] == 1
    assert res["lot_ids"] == [8001, 8002]

    async with db.execute("SELECT id, status FROM MarketListings ORDER BY id") as cur:
        statuses = dict(await cur.fetchall())
    assert statuses == {8001: "expired_returned", 8002: "expired", 8003: "active"}

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ?", (seller,)) as cur:
        items = json.loads((await cur.fetchone())[0])
    assert items.get("knife_gun") is True
    assert not items.get("owned_hat_cap")

    # Cannot double-restore via cancel_market_listing
    ok_c, _, _ = await market_engine.cancel_market_listing(db, 8001, seller, "b")
    assert ok_c is False
