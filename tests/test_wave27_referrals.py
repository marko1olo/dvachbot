# -*- coding: utf-8 -*-
"""
tests/test_wave27_referrals.py — Anti-Abuse, Late-Bind Rescue, Deferred Activation & UX Tests
for common/referral_engine.py (strictly isolated_test_db).
"""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.db_pool
from common.referral_engine import (
    PASSIVE_SEED_BALANCE_MAX,
    REFERRAL_GRACE_WINDOW_SEC,
    REFERRAL_MAX_DAILY_REWARDS,
    REFERRAL_MIN_POSTS_FOR_ACTIVATION,
    REFERRAL_REWARD_REFEREE,
    REFERRAL_REWARD_REFERRER,
    activate_pending_referral,
    classify_referral_eligibility,
    format_referral_dashboard_message,
    get_referral_stats,
    handle_referral_command,
    process_referral_activation,
    process_start_referral,
)
from tests.test_anti_neuroslop_and_flavor import BANNED_SOY_PHRASES, assert_valid_telegram_html


async def _seed_boards(db, boards=("b", "sex", "a")):
    for b in boards:
        await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (b, f"/{b}/"))
    await db.commit()


async def _ensure_posts_shadow_reject_col(db):
    async with db.execute("PRAGMA table_info(Posts)") as cur:
        cols = {str(r[1]) for r in await cur.fetchall()}
    if "is_shadow_reject" not in cols:
        await db.execute("ALTER TABLE Posts ADD COLUMN is_shadow_reject INTEGER DEFAULT 0")
    if "is_shadow" not in cols:
        await db.execute("ALTER TABLE Posts ADD COLUMN is_shadow INTEGER DEFAULT 0")


async def _insert_post(db, author_id: int, board_id: str = "b", *, is_shadow: int = 0, is_shadow_reject: int = 0):
    await _ensure_posts_shadow_reject_col(db)
    await db.execute(
        "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow, is_shadow_reject) "
        "VALUES (?, ?, '{\"text\": \"test post\"}', ?, ?, ?)",
        (board_id, author_id, time.time(), is_shadow, is_shadow_reject),
    )


@pytest.mark.asyncio
async def test_multiboard_veteran_blocked_globally(isolated_test_db):
    """Veteran with 28 posts on /sex/ and 0/0 on /b/ MUST be rejected on /b/ (no LIMIT 1 loophole)."""
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7001001
    veteran_id = 7001002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status) VALUES (?, 'b', 0.0, 0, 'active')",
        (veteran_id,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status) VALUES (?, 'sex', 550.0, 28, 'active')",
        (veteran_id,),
    )
    await db.commit()

    bot = AsyncMock()
    ok, reason, _ = await process_referral_activation(db, bot, veteran_id, referrer_id, board_id="b")
    assert not ok
    assert reason == "not_new_user"
    bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_stale_posts_count_zero_with_real_posts_blocked(isolated_test_db):
    """User with Users.posts_count=0 and 10 ₪ seed but real Posts rows MUST be rejected."""
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7002001
    author_id = 7002002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status) VALUES (?, 'b', 10.0, 0, 'active')",
        (author_id,),
    )
    await _insert_post(db, author_id, "b")
    await db.commit()

    bot = AsyncMock()
    ok, reason, _ = await process_referral_activation(db, bot, author_id, referrer_id, board_id="b")
    assert not ok
    assert reason == "not_new_user"


@pytest.mark.asyncio
@pytest.mark.parametrize("passive_cat,amount", [
    ("ny_helicopter", 1700.0),
    ("ny_auto_gift", 2100.0),
    ("newbie_grant", 500.0),
    ("daily_airdrop", 100.0),
    ("airdrop", 250.0),
    ("reaction_bonus", 150.0),
])
async def test_passive_drop_newcomer_late_binds_as_pending(isolated_test_db, passive_cat, amount):
    """Newcomer who received a passive grant/drop BEFORE clicking ref_<code> is NOT killed — binds as pending."""
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7003001
    referee_id = 7003100 + hash(passive_cat) % 1000
    now_ts = time.time()
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', ?, 0, 'active', ?)",
        (referee_id, amount, now_ts - 3600),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (?, ?, ?, 'passive drop', ?)",
        (referee_id, amount, passive_cat, int(now_ts)),
    )
    await db.commit()

    bot = AsyncMock()
    ok, reason, details = await process_referral_activation(db, bot, referee_id, referrer_id, board_id="b")
    assert ok
    assert reason == "pending"
    assert details["is_late_bind"] is True
    assert details["required_posts"] == REFERRAL_MIN_POSTS_FOR_ACTIVATION

    # No immediate payout yet; referrals_count still 0
    async with db.execute("SELECT status FROM Referrals WHERE referred_id = ?", (referee_id,)) as cur:
        assert (await cur.fetchone())[0] == "pending"
    async with db.execute("SELECT balance FROM Users WHERE user_id = ?", (referee_id,)) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(amount)
    async with db.execute("SELECT COUNT(*) FROM Users WHERE user_id = ?", (referrer_id,)) as cur:
        assert (await cur.fetchone())[0] == 0

    # Zero raw user_id / is_isolated leakage in both pending DMs
    assert bot.send_message.await_count == 2
    for call in bot.send_message.await_args_list:
        txt = call.args[1]
        assert str(referrer_id) not in txt
        assert str(referee_id) not in txt
        assert "is_isolated" not in txt
        assert_valid_telegram_html(txt, "pending_dm")


@pytest.mark.asyncio
async def test_legacy_seed_vs_unexplained_balance_and_grace_window(isolated_test_db):
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7004001
    now_ts = time.time()

    # 1. Legacy 12 ₪ seed with no tx and created_at=0 -> eligible late-bind
    seed_uid = 7004002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', ?, 0, 'active', 0)",
        (seed_uid, PASSIVE_SEED_BALANCE_MAX - 3.0),
    )
    # 2. Unexplained 500 ₪ balance with no tx -> rejected
    unexplained_uid = 7004003
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', 500.0, 0, 'active', ?)",
        (unexplained_uid, now_ts - 600),
    )
    # 3. Old account (> 7d) with passive drop -> grace_window_expired
    old_uid = 7004004
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', 1700.0, 0, 'active', ?)",
        (old_uid, now_ts - REFERRAL_GRACE_WINDOW_SEC - 3600),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (?, 1700.0, 'ny_helicopter', 'old drop', ?)",
        (old_uid, int(now_ts - 3600)),
    )
    # 4. Legacy created_at=0 passive drop -> eligible late-bind (deferred 3 posts)
    legacy_drop_uid = 7004005
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', 1700.0, 0, 'active', 0)",
        (legacy_drop_uid,),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (?, 1700.0, 'ny_helicopter', 'drop', ?)",
        (legacy_drop_uid, int(now_ts)),
    )
    await db.commit()

    assert await classify_referral_eligibility(db, seed_uid, referrer_id, now_ts) == (True, "eligible_late_bind", True)
    assert await classify_referral_eligibility(db, unexplained_uid, referrer_id, now_ts) == (False, "not_new_user", False)
    assert await classify_referral_eligibility(db, old_uid, referrer_id, now_ts) == (False, "grace_window_expired", False)
    assert await classify_referral_eligibility(db, legacy_drop_uid, referrer_id, now_ts) == (True, "eligible_late_bind", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("active_cat", ["work", "casino", "shop", "pay", "tax"])
async def test_active_economy_user_with_zero_posts_blocked(isolated_test_db, active_cat):
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7005001
    uid = 7005100 + hash(active_cat) % 1000
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', 100.0, 0, 'active', ?)",
        (uid, time.time() - 600),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (?, 50.0, ?, 'active tx', ?)",
        (uid, active_cat, int(time.time())),
    )
    await db.commit()

    ok, reason, _ = await classify_referral_eligibility(db, uid, referrer_id)
    assert not ok
    assert reason == "not_new_user"


@pytest.mark.asyncio
async def test_mutual_referral_and_bans_blocked(isolated_test_db):
    db = isolated_test_db
    await _seed_boards(db)
    a_id, b_id, banned_id = 7006001, 7006002, 7006003
    bot = AsyncMock()

    # A refers B -> succeeds
    ok, reason, _ = await process_referral_activation(db, bot, b_id, a_id, board_id="b")
    assert ok and reason == "success"

    # B tries to refer A -> mutual_referral
    ok_mut, reason_mut, _ = await process_referral_activation(db, bot, a_id, b_id, board_id="b")
    assert not ok_mut and reason_mut == "mutual_referral"

    # Banned referrer / referee blocked
    await db.execute(
        "INSERT INTO Users (user_id, board_id, status) VALUES (?, 'b', 'banned')",
        (banned_id,),
    )
    await db.commit()
    ok_rban, r_rban, _ = await process_referral_activation(db, bot, 7006004, banned_id, board_id="b")
    assert not ok_rban and r_rban == "referrer_banned"
    ok_eban, r_eban, _ = await process_referral_activation(db, bot, banned_id, 7006005, board_id="b")
    assert not ok_eban and r_eban == "referee_banned"


@pytest.mark.asyncio
async def test_referrer_daily_cap_enforced(isolated_test_db):
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7007001
    bot = AsyncMock()

    for i in range(REFERRAL_MAX_DAILY_REWARDS):
        ok, reason, _ = await process_referral_activation(db, bot, 7007100 + i, referrer_id, board_id="b")
        assert ok and reason == "success"

    ok_cap, reason_cap, _ = await process_referral_activation(db, bot, 7007999, referrer_id, board_id="b")
    assert not ok_cap and reason_cap == "referrer_daily_cap"

    # Also enforced when activating a pending referral
    pend_uid = 7007888
    await db.execute(
        "INSERT INTO Referrals (referrer_id, referred_id, board_id, reward_amount, created_at, status) "
        "VALUES (?, ?, 'b', ?, ?, 'pending')",
        (referrer_id, pend_uid, REFERRAL_REWARD_REFERRER, time.time()),
    )
    for _ in range(REFERRAL_MIN_POSTS_FOR_ACTIVATION):
        await _insert_post(db, pend_uid, "b")
    await db.commit()

    ok_act, reason_act, _ = await activate_pending_referral(db, bot, pend_uid)
    assert not ok_act and reason_act == "referrer_daily_cap"


@pytest.mark.asyncio
async def test_deferred_activation_after_3_real_posts_ignores_shadow_spam_and_is_idempotent(isolated_test_db):
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7008001
    referee_id = 7008002
    now_ts = time.time()
    bot = AsyncMock()

    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', 1700.0, 0, 'active', ?)",
        (referee_id, now_ts - 600),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (?, 1700.0, 'ny_helicopter', 'drop', ?)",
        (referee_id, int(now_ts)),
    )
    await db.commit()

    ok, reason, _ = await process_referral_activation(db, bot, referee_id, referrer_id, board_id="b")
    assert ok and reason == "pending"

    # Stats for referrer show pending separately (do NOT inflate earned)
    r_stats = await get_referral_stats(db, referrer_id)
    assert r_stats["referrals_count"] == 0
    assert r_stats["total_earned"] == 0.0
    assert r_stats["pending_count"] == 1
    assert r_stats["pending_earned"] == pytest.approx(REFERRAL_REWARD_REFERRER)

    # 1 real post -> insufficient
    await _insert_post(db, referee_id, "b")
    await db.commit()
    ok1, r1, d1 = await activate_pending_referral(db, bot, referee_id)
    assert not ok1 and r1 == "insufficient_posts" and d1["current_posts"] == 1

    # Incoming stats for referee show 1/3 progress with masked inviter
    e_stats = await get_referral_stats(db, referee_id)
    assert e_stats["incoming_status"] == "pending"
    assert e_stats["incoming_posts"] == 1
    assert e_stats["incoming_required_posts"] == 3
    assert str(referrer_id) not in (e_stats["incoming_referrer_masked"] or "")

    # 1 more real + 2 shadow / shadow-rejected -> STILL only 2/3!
    await _insert_post(db, referee_id, "b")
    await _insert_post(db, referee_id, "b", is_shadow=1)
    await _insert_post(db, referee_id, "b", is_shadow_reject=1)
    await db.commit()
    ok2, r2, d2 = await activate_pending_referral(db, bot, referee_id)
    assert not ok2 and r2 == "insufficient_posts" and d2["current_posts"] == 2

    # 3rd real post -> ACTIVATES!
    await _insert_post(db, referee_id, "b")
    await db.commit()
    bot.send_message.reset_mock()
    ok3, r3, d3 = await activate_pending_referral(db, bot, referee_id)
    assert ok3 and r3 == "activated"
    assert d3["current_posts"] == 3

    async with db.execute("SELECT balance, referrals_count FROM Users WHERE user_id = ?", (referrer_id,)) as cur:
        assert await cur.fetchone() == (REFERRAL_REWARD_REFERRER, 1)
    async with db.execute("SELECT balance FROM Users WHERE user_id = ?", (referee_id,)) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(1700.0 + REFERRAL_REWARD_REFEREE)
    async with db.execute(
        "SELECT category, amount FROM UserTransactions WHERE category IN ('referral', 'referral_welcome') ORDER BY id"
    ) as cur:
        assert await cur.fetchall() == [("referral", REFERRAL_REWARD_REFERRER), ("referral_welcome", REFERRAL_REWARD_REFEREE)]

    # Both celebratory DMs sent with zero raw user_id / is_isolated leakage
    assert bot.send_message.await_count == 2
    for call in bot.send_message.await_args_list:
        txt = call.args[1]
        assert str(referrer_id) not in txt
        assert str(referee_id) not in txt
        assert "is_isolated" not in txt
        assert_valid_telegram_html(txt, "activated_dm")

    # Idempotency: repeat call does NOT double-credit
    ok4, r4, _ = await activate_pending_referral(db, bot, referee_id)
    assert not ok4 and r4 == "no_pending_referral"
    async with db.execute("SELECT balance, referrals_count FROM Users WHERE user_id = ?", (referrer_id,)) as cur:
        assert await cur.fetchone() == (REFERRAL_REWARD_REFERRER, 1)


@pytest.mark.asyncio
async def test_handle_referral_command_lazy_settles_pending_and_renders_crosslinks(isolated_test_db):
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7009001
    referee_id = 7009002
    now_ts = time.time()

    await db.execute(
        "INSERT INTO Referrals (referrer_id, referred_id, board_id, reward_amount, created_at, status) "
        "VALUES (?, ?, 'b', ?, ?, 'pending')",
        (referrer_id, referee_id, REFERRAL_REWARD_REFERRER, now_ts),
    )
    for _ in range(3):
        await _insert_post(db, referee_id, "b")
    await db.commit()

    msg = AsyncMock()
    msg.from_user = MagicMock(id=referrer_id)
    msg.bot = AsyncMock()
    msg.bot.get_me = AsyncMock(return_value=MagicMock(username="dvach_chatbot"))

    with patch.object(common.db_pool, "_db_connection", db):
        await handle_referral_command(msg, board_id="b", stream="ru")

    msg.answer.assert_awaited_once()
    sent_text = msg.answer.await_args.args[0]
    kb = msg.answer.await_args.kwargs["reply_markup"]
    assert "22,320 ₪" in sent_text
    assert str(referrer_id) not in sent_text
    assert str(referee_id) not in sent_text
    assert "is_isolated" not in sent_text
    callbacks = {b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data}
    assert {"prof_wallet", "economy_daily", "work_main_hub", "gen_invite_pic:b"}.issubset(callbacks)

    async with db.execute("SELECT status FROM Referrals WHERE referred_id = ?", (referee_id,)) as cur:
        assert (await cur.fetchone())[0] == "active"


@pytest.mark.asyncio
async def test_dashboard_pending_and_incoming_html_antislop_multilingual():
    for stream in ("ru", "en", "jp"):
        stats = {
            "referrals_count": 2,
            "total_earned": 2 * REFERRAL_REWARD_REFERRER,
            "pending_count": 3,
            "pending_earned": 3 * REFERRAL_REWARD_REFERRER,
            "incoming_status": "pending",
            "incoming_posts": 1,
            "incoming_required_posts": 3,
            "incoming_referrer_masked": "Анон [X1Y2]",
        }
        text, kb = format_referral_dashboard_message(
            user_id=99887766,
            bot_username="dvach_chatbot",
            ref_code="Sholter5",
            stats=stats,
            board_id="b",
            stream=stream,
        )
        assert_valid_telegram_html(text, f"wave27.dash.{stream}")
        assert "99887766" not in text
        assert "is_isolated" not in text
        assert "1/3" in text
        assert "3" in text
        low = text.lower()
        for banned in BANNED_SOY_PHRASES:
            assert banned not in low, f"Banned slop '{banned}' in {stream} dashboard"
        cbs = {b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data}
        assert {"prof_wallet", "economy_daily", "work_main_hub"}.issubset(cbs)


@pytest.mark.asyncio
async def test_process_start_referral_handles_r_prefix_and_late_bind(isolated_test_db):
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7010001
    referee_id = 7010002
    await db.execute("INSERT INTO ReferralAliases (code, user_id) VALUES ('TestRef7', ?)", (referrer_id,))
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, created_at) "
        "VALUES (?, 'b', 100.0, 0, 'active', ?)",
        (referee_id, time.time() - 300),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) "
        "VALUES (?, 100.0, 'daily_airdrop', 'drop', ?)",
        (referee_id, int(time.time())),
    )
    await db.commit()

    bot = AsyncMock()
    handled = await process_start_referral(db, bot, referee_id, "/start r_TestRef7", board_id="b", stream="ru")
    assert handled is True
    async with db.execute("SELECT status FROM Referrals WHERE referred_id = ?", (referee_id,)) as cur:
        assert (await cur.fetchone())[0] == "pending"


@pytest.mark.asyncio
async def test_duplicate_insert_race_never_double_credits(isolated_test_db):
    """Even if Referrals row is inserted concurrently before activation, balance is credited only once."""
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7011001
    referee_id = 7011002
    bot = AsyncMock()

    ok1, reason1, _ = await process_referral_activation(db, bot, referee_id, referrer_id, board_id="b")
    ok2, reason2, _ = await process_referral_activation(db, bot, referee_id, referrer_id, board_id="b")
    assert ok1 and reason1 == "success"
    assert not ok2 and reason2 == "already_referred"

    async with db.execute("SELECT balance, referrals_count FROM Users WHERE user_id = ?", (referrer_id,)) as cur:
        assert await cur.fetchone() == (REFERRAL_REWARD_REFERRER, 1)
    async with db.execute("SELECT balance FROM Users WHERE user_id = ?", (referee_id,)) as cur:
        assert (await cur.fetchone())[0] == pytest.approx(REFERRAL_REWARD_REFEREE)
    async with db.execute(
        "SELECT COUNT(*) FROM UserTransactions WHERE category IN ('referral', 'referral_welcome')"
    ) as cur:
        assert (await cur.fetchone())[0] == 2


@pytest.mark.asyncio
async def test_posts_without_is_shadow_reject_column_supported(isolated_test_db):
    """Minimal Posts schema (as in isolated_test_db without is_shadow_reject) activates cleanly."""
    db = isolated_test_db
    await _seed_boards(db)
    referrer_id = 7012001
    referee_id = 7012002
    bot = AsyncMock()

    await db.execute(
        "INSERT INTO Referrals (referrer_id, referred_id, board_id, reward_amount, created_at, status) "
        "VALUES (?, ?, 'b', ?, ?, 'pending')",
        (referrer_id, referee_id, REFERRAL_REWARD_REFERRER, time.time()),
    )
    for _ in range(3):
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp) VALUES ('b', ?, '{\"text\": \"clean\"}', ?)",
            (referee_id, time.time()),
        )
    await db.commit()

    ok, reason, details = await activate_pending_referral(db, bot, referee_id)
    assert ok and reason == "activated"
    assert details["current_posts"] == 3
