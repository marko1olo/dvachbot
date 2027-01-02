# -*- coding: utf-8 -*-
"""
Targeted security, atomicity, and regression tests for Wave 6 Worker 3:
- criminal_syndicate_engine.py
- bank_engine.py
- wardrobe_engine.py
- whale_economy_engine.py
- auction_engine.py
- combat_moderation_engine.py
- economy_extension.py
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.database
import common.db_pool
from auction_engine import (
    _ACTIVE_RAIDS,
    cb_auction_page,
    cb_raid_join,
    check_raid_proletarian,
    cmd_auction,
    cmd_bid,
    cmd_raid_oligarch,
)
from bank_engine import (
    cb_bank_do_deposit,
    cb_bank_withdraw_all_ready,
    cb_bank_withdraw_confirm,
    cb_bank_withdraw_sel,
    cmd_deposit,
    cmd_withdraw,
)
from combat_moderation_engine import (
    CombatAppealSession,
    active_combat_appeals,
    callback_combat_bail,
)
from criminal_syndicate_engine import (
    cmd_arrest,
    cmd_bribe_cop,
    cmd_buy_darknet,
    cmd_chloroform,
    cmd_darknet,
    cmd_fake_passport,
    cmd_lawyer,
    cmd_pickpocket,
    cmd_scout,
    cmd_surrender,
    execute_arrest,
    execute_pickpocket,
    format_jail_board,
    handle_darknet_item_buy,
    sync_user_criminal_status,
)
from economy_extension import (
    cb_work_action,
    cb_work_claim_quests,
    cmd_heist,
)
from wardrobe_engine import (
    apply_armor_durability_hit,
    get_equipped_gear,
    get_wardrobe_total_stats,
)
from whale_economy_engine import (
    ensure_auction_schema,
    execute_oligarch_raid,
    finish_active_auctions,
    process_daily_wealth_tax,
)


def _make_msg(user_id: int, text: str, chat_id: int | None = None, board_id: str = "b", reply_to=None):
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=user_id, first_name=f"U{user_id}", is_bot=False)
    msg.chat = SimpleNamespace(id=chat_id if chat_id is not None else -100123456, type="supergroup")
    msg.text = text
    msg.caption = None
    msg.board_id = board_id
    msg.message_id = 101
    msg.reply_to_message = reply_to
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    msg.answer = AsyncMock()
    msg.reply = AsyncMock()
    msg.delete = AsyncMock()
    return msg


def _make_cb(user_id: int, data: str, chat_id: int = -100123456, chat_type: str = "supergroup"):
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, first_name=f"U{user_id}", is_bot=False)
    cb.data = data
    cb.answer = AsyncMock()
    cb._answered = False
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock()
    cb.message = MagicMock()
    cb.message.chat = SimpleNamespace(id=chat_id, type=chat_type)
    cb.message.board_id = "b"
    cb.message.photo = None
    cb.message.caption = None
    cb.message.text = "menu"
    cb.message.message_id = 202
    cb.message.reply_to_message = None
    cb.message.edit_text = AsyncMock()
    cb.message.edit_caption = AsyncMock()
    cb.message.edit_reply_markup = AsyncMock()
    cb.message.answer = AsyncMock()
    return cb


async def _ensure_boards(db):
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'Бред'), ('po', 'Политика')")


# =============================================================================
# 1. CRIMINAL SYNDICATE ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_failed_pickpocket_broke_thief_never_mints_cash(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    thief, victim = 910001, 910002

    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 0.0, 50, ?)",
        (thief, json.dumps({"lockpick": 2})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 5000.0, 50, '{}')",
        (victim,),
    )

    ok, _, meta = await execute_pickpocket(db, thief, victim, "b", roll=0.99)
    assert ok is False
    assert meta["caught"] is True
    assert meta["penalty"] == 0.0
    assert await common.database.get_user_global_balance(db, thief) == 0.0
    assert await common.database.get_user_global_balance(db, victim) == 5000.0

    # Pepperspray path with 0 ₪ thief must also not mint cash
    await db.execute(
        "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
        (json.dumps({"pepperspray_gun": True}), victim),
    )
    ok_p, _, meta_p = await execute_pickpocket(db, thief, victim, "b", roll=0.10)
    assert ok_p is False
    assert meta_p["peppersprayed"] is True
    assert meta_p["penalty"] == 0.0
    assert await common.database.get_user_global_balance(db, victim) == 5000.0


@pytest.mark.asyncio
async def test_fake_ksiva_failed_debit_never_credits_abu_fund(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    officer, criminal = 910010, 910011

    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0.0, ?)",
        (officer, json.dumps({"fake_ksiva": 1})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 1000.0, ?)",
        (criminal, json.dumps({"wanted_stars": 2, "bounty_pool": 10000.0})),
    )
    fund_before = await common.database.get_abu_fund_total(db)

    with patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)):
        ok, _, meta = await execute_arrest(db, officer, criminal, "b", fake_roll=0.10)
    assert ok is False
    assert meta["backfire"] is True
    assert meta["fine"] == 0.0
    assert await common.database.get_abu_fund_total(db) == fund_before

    # Even if balance exists, mocked failed debit must NOT credit Abu Fund
    await db.execute(
        "UPDATE Users SET balance = 20000.0, active_items = ? WHERE user_id = ? AND board_id = 'b'",
        (json.dumps({"fake_ksiva": 1}), officer),
    )
    with (
        patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.deduct_user_global_balance", new=AsyncMock(return_value=(False, 20000.0))),
    ):
        ok2, _, meta2 = await execute_arrest(db, officer, criminal, "b", fake_roll=0.10)
    assert ok2 is False
    assert meta2["fine"] == 0.0
    assert await common.database.get_abu_fund_total(db) == fund_before


@pytest.mark.asyncio
async def test_pickpocket_and_arrest_reject_self_target(isolated_test_db):
    db = isolated_test_db
    uid = 910020
    ok_p, _, meta_p = await execute_pickpocket(db, uid, uid, "b", roll=0.01)
    assert ok_p is False
    assert meta_p["self_target"] is True

    ok_a, _, meta_a = await execute_arrest(db, uid, uid, "b")
    assert ok_a is False
    assert meta_a["self_target"] is True


@pytest.mark.asyncio
async def test_cmd_surrender_no_duplicate_mutes(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    uid = 910030
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 100.0, ?)",
        (uid, json.dumps({"wanted_stars": 3, "bounty_pool": 15000.0})),
    )

    msg = _make_msg(uid, "/surrender")
    with (
        patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
    ):
        await cmd_surrender(msg, board_id="b")
        # Re-want and surrender again
        await db.execute(
            "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
            (json.dumps({"wanted_stars": 2, "bounty_pool": 10000.0}), uid),
        )
        await cmd_surrender(msg, board_id="b")

    async with db.execute(
        "SELECT COUNT(*), MIN(thread_id) FROM Mutes WHERE user_id = ? AND board_id = 'b' AND mute_type = 'arrest'",
        (uid,),
    ) as cur:
        cnt, thr = await cur.fetchone()
    assert cnt == 1
    assert thr == ""


@pytest.mark.asyncio
async def test_criminal_shadow_mute_blocks_public_reply_and_escapes_html(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    uid = 910040
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, ?)",
        (uid, json.dumps({"wanted_stars": 2, "bounty_pool": 10000.0})),
    )
    await db.execute(
        "INSERT INTO Mutes (user_id, board_id, mute_type, thread_id, expires_at, reason) VALUES (?, 'b', 'arrest', '', ?, ?)",
        (uid, time.time() + 600, "<script>alert(1)</script>"),
    )

    handlers = [
        (cmd_scout, "/scout"),
        (cmd_pickpocket, "/pickpocket"),
        (cmd_arrest, "/arrest"),
        (cmd_darknet, "/darknet"),
        (cmd_buy_darknet, "/buy_darknet lockpick"),
        (cmd_bribe_cop, "/bribe_cop"),
        (cmd_chloroform, "/chloroform"),
        (cmd_fake_passport, "/fake_passport"),
        (cmd_lawyer, "/lawyer"),
        (cmd_surrender, "/surrender"),
    ]
    with (
        patch("common.db_pool.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=True)),
    ):
        for fn, text in handlers:
            msg = _make_msg(uid, text)
            await fn(msg, board_id="b")
            msg.answer.assert_not_called()

    # Corrupt JSON in sync_user_criminal_status must not crash or clobber corrupt row
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'po', 0.0, '{bad json')",
        (uid,),
    )
    await sync_user_criminal_status(db, uid, {"wanted_stars": 4, "bounty_pool": 20000.0})
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'po'", (uid,)
    ) as cur:
        assert (await cur.fetchone())[0] == "{bad json"
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)
    ) as cur:
        assert json.loads((await cur.fetchone())[0])["wanted_stars"] == 4

    # HTML escaping on unknown darknet item and jail reason
    ok_d, msg_d, _ = await handle_darknet_item_buy(db, uid, "b", "<img src=x onerror=1>")
    assert ok_d is False
    assert "<img" not in msg_d
    assert "&lt;img" in msg_d

    jail_txt = await format_jail_board(db, caller_id=uid)
    assert "<script>" not in jail_txt
    assert "&lt;script&gt;" in jail_txt


# =============================================================================
# 2. BANK ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_bank_callback_guards_and_html_handling(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    uid = 920001
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'b', 5000.0, '{}', 0)",
        (uid,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items, is_isolated) VALUES (?, 'po', 0.0, '{}', 1)",
        (uid,),
    )

    # Shadow-muted -> silent answer
    cb_sm = _make_cb(uid, "bank_do_deposit:sych:500")
    with (
        patch("bank_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=True)),
    ):
        await cb_bank_do_deposit(cb_sm, board_id="b")
    cb_sm.answer.assert_called_once()
    assert cb_sm.answer.call_args.args == ()

    # Regular muted -> alert rejection
    cb_m = _make_cb(uid, "bank_do_deposit:sych:500")
    with (
        patch("bank_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=True)),
    ):
        await cb_bank_do_deposit(cb_m, board_id="b")
    assert "муте" in cb_m.answer.call_args.args[0].lower()

    # Cross-board isolated -> alert rejection
    cb_iso = _make_cb(uid, "bank_do_deposit:sych:500")
    with (
        patch("bank_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
    ):
        await cb_bank_do_deposit(cb_iso, board_id="b")
    assert "самоизоляции" in cb_iso.answer.call_args.args[0].lower()

    # Callback alerts must strip HTML instead of emitting &lt;b&gt;
    html_err = "🚨 <b>СЛУЖБА БЕЗОПАСНОСТИ</b>: отказ"
    dep_stub = [{
        "id": 77,
        "tier_id": "sych",
        "tier_name": "Сейф Сыча",
        "short_name": "Сейф Сыча",
        "principal": 100.0,
        "accrued_interest": 0.0,
        "total_value": 100.0,
        "daily_rate": 0.005,
        "is_locked": False,
        "remaining_lock_sec": 0,
    }]
    with (
        patch("bank_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("bank_engine._get_bank_wanted_stars", new=AsyncMock(return_value=0)),
        patch("bank_engine.get_user_bank_summary", new=AsyncMock(return_value=(100.0, 0.0, dep_stub))),
        patch("bank_engine.withdraw_bank_deposit", new=AsyncMock(return_value=(False, 0.0, 0.0, 0.0, 0.0, False, html_err))),
    ):
        for fn, data in (
            (cb_bank_withdraw_sel, "bank_withdraw_sel:77"),
            (cb_bank_withdraw_confirm, "bank_withdraw_confirm:77"),
            (cb_bank_withdraw_all_ready, "bank_withdraw_all_ready"),
        ):
            cb = _make_cb(uid, data)
            await fn(cb, board_id="b")
            alert_text = cb.answer.call_args.args[0]
            assert "&lt;b&gt;" not in alert_text
            assert "<b>" not in alert_text
            assert "СЛУЖБА БЕЗОПАСНОСТИ" in alert_text

    # cmd_deposit blocks cross-board self-isolation just like cb_bank_do_deposit
    msg_d_iso = _make_msg(uid, "/deposit 500 sych")
    with (
        patch("bank_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("bank_engine.create_bank_deposit", new=AsyncMock(return_value=(False, {}, html_err))),
    ):
        await cmd_deposit(msg_d_iso, board_id="b")
    assert "самоизоляции" in msg_d_iso.answer.call_args.args[0].lower()

    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (uid,))

    # cmd_deposit & cmd_withdraw preserve <b> instead of escaping to &lt;b&gt;
    msg_d = _make_msg(uid, "/deposit 500 sych")
    with (
        patch("bank_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("bank_engine.create_bank_deposit", new=AsyncMock(return_value=(False, {}, html_err))),
    ):
        await cmd_deposit(msg_d, board_id="b")
    assert "&lt;b&gt;" not in msg_d.answer.call_args.args[0]
    assert "<b>СЛУЖБА БЕЗОПАСНОСТИ</b>" in msg_d.answer.call_args.args[0]

    msg_w = _make_msg(uid, "/withdraw 77")
    with (
        patch("bank_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.bot_helpers._get_user_active_items", new=AsyncMock(return_value={})),
        patch("bank_engine.get_user_bank_summary", new=AsyncMock(return_value=(100.0, 0.0, dep_stub))),
        patch("bank_engine.withdraw_bank_deposit", new=AsyncMock(return_value=(False, 0.0, 0.0, 0.0, 0.0, False, html_err))),
    ):
        await cmd_withdraw(msg_w, board_id="b")
    assert "&lt;b&gt;" not in msg_w.answer.call_args.args[0]
    assert "<b>СЛУЖБА БЕЗОПАСНОСТИ</b>" in msg_w.answer.call_args.args[0]


# =============================================================================
# 3. WHALE ECONOMY ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_finish_active_auctions_survives_corrupt_winner_json(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    await ensure_auction_schema(db)
    now = time.time()

    bad_winner, good_winner = 930001, 930002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 100.0, '{corrupt')",
        (bad_winner,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 100.0, '{}')",
        (good_winner,),
    )
    await db.execute(
        """
        INSERT INTO Auctions (
            lot_type, title, description, start_price, min_bid_step, current_bid,
            current_winner_id, current_winner_name, board_id, status, starts_at, ends_at, created_at
        ) VALUES ('board_pin', 'Pin Bad', 'd', 1000.0, 100.0, 2000.0, ?, 'Bad', 'b', 'active', ?, ?, ?)
        """,
        (bad_winner, now - 3600, now - 10, now - 3600),
    )
    await db.execute(
        """
        INSERT INTO Auctions (
            lot_type, title, description, start_price, min_bid_step, current_bid,
            current_winner_id, current_winner_name, board_id, status, starts_at, ends_at, created_at
        ) VALUES ('custom_badge', 'Gold Star', 'd', 1000.0, 100.0, 3000.0, ?, 'Good', 'b', 'active', ?, ?, ?)
        """,
        (good_winner, now - 3600, now - 5, now - 3600),
    )
    fund_before = await common.database.get_abu_fund_total(db)

    finished = await finish_active_auctions(db)
    assert len(finished) == 2
    assert await common.database.get_abu_fund_total(db) == fund_before + 5000.0

    # Corrupt winner's blob was NOT overwritten with {}
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (bad_winner,)
    ) as cur:
        assert (await cur.fetchone())[0] == "{corrupt"

    # Good winner received converted chaos lot (custom_badge -> cyberchad_hit voucher, no vanity badge written)
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (good_winner,)
    ) as cur:
        good_ai = json.loads((await cur.fetchone())[0])
        assert good_ai.get("cyberchad_hit_vouchers") == 1
        assert "custom_badge" not in good_ai


@pytest.mark.asyncio
async def test_cross_board_is_isolated_and_wealth_tax_batch_posts(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    oligarch = 930100
    workers = [930101, 930102, 930103, 930104, 930105]

    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'b', 500000.0, 100, 0)",
        (oligarch,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'po', 0.0, 0, 1)",
        (oligarch,),
    )
    for wid in workers:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'b', 100.0, 40, 0)",
            (wid,),
        )
    # One worker isolated on 'po' must disqualify the raid (only 4 left)
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'po', 0.0, 0, 1)",
        (workers[0],),
    )

    res_voter = await execute_oligarch_raid(db, workers, target_id=oligarch, board_id="b")
    assert res_voter["ok"] is False
    assert "Недостаточно квалифицированных рабочих" in res_voter["error"]

    # Un-isolate worker, keep oligarch isolated on 'po'
    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ? AND board_id = 'po'", (workers[0],))
    res_target = await execute_oligarch_raid(db, workers, target_id=oligarch, board_id="b")
    assert res_target["ok"] is False
    assert "самоизоляции" in res_target["error"]

    # check_raid_proletarian also aggregates cross-board
    await db.execute("UPDATE Users SET is_isolated = 1 WHERE user_id = ? AND board_id = 'po'", (workers[0],))
    ok_p, reason_p = await check_raid_proletarian(db, workers[0])
    assert ok_p is False
    assert "самоизоляции" in reason_p

    # process_daily_wealth_tax chunked idle lookup: active poster gets normal rate, idle gets 1.5x
    now = time.time()
    active_whale, idle_whale = 930201, 930202
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 1000000.0, 0)",
        (active_whale,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, is_isolated) VALUES (?, 'b', 1000000.0, 0)",
        (idle_whale,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (99001, 'b', 1, ?, '{}', ?)",
        (active_whale, now - 3600),
    )
    res_tax = await process_daily_wealth_tax(db)
    by_uid = {d["user_id"]: d["tax"] for d in res_tax["details"]}
    assert by_uid[active_whale] == 25000.0
    assert by_uid[idle_whale] == 37500.0


# =============================================================================
# 4. AUCTION ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_auction_double_answer_isdecimal_and_raid_admin_gate(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    await ensure_auction_schema(db)

    uid = 940001
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'b', 1000.0, 40, 0)",
        (uid,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated) VALUES (?, 'po', 0.0, 0, 1)",
        (uid,),
    )

    # cmd_bid rejects cross-board isolated user
    msg_bid = _make_msg(uid, "/bid 1 500")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
    ):
        await cmd_bid(msg_bid)
    assert "самоизоляции" in msg_bid.reply.call_args.args[0].lower()

    # cb_auction_page answers only ONCE when no auctions exist, and treats Arabic-Indic digit as page 1
    cb_page = _make_cb(uid, "auc_page:٢")
    with patch("auction_engine.get_pool", new=AsyncMock(return_value=db)):
        await cb_auction_page(cb_page)
    assert cb_page.answer.call_count == 1

    # cmd_auction with non-ASCII digit doesn't crash
    msg_auc = _make_msg(uid, "/auction ٢")
    with patch("auction_engine.get_pool", new=AsyncMock(return_value=db)):
        await cmd_auction(msg_auc, board_id="b")
    msg_auc.reply.assert_called_once()

    # cb_raid_join answers only ONCE on expired raid
    _ACTIVE_RAIDS.clear()
    cb_raid = _make_cb(uid, "raid_join_nonexistent")
    await cb_raid_join(cb_raid)
    assert cb_raid.answer.call_count == 1

    # Non-admin direct 5-voter raid trigger is blocked
    await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (uid,))
    msg_raid = _make_msg(uid, "/raid_oligarch 1,2,3,4,5 999")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("common.config.ADMIN_IDS", []),
    ):
        await cmd_raid_oligarch(msg_raid, board_id="b")
    assert "администраторам" in msg_raid.reply.call_args.args[0].lower()


# =============================================================================
# 5. WARDROBE ENGINE
# =============================================================================

def test_wardrobe_damage_1_pct_no_mutation_and_missing_expires():
    now = int(time.time())

    # damage_pct=1.0 must mean 1%, NOT 100%
    items_dur = {"equipped_torso": "body_cloak", "body_cloak_expires": now + 3600}
    ok, _ = apply_armor_durability_hit(items_dur, slot="body", damage_pct=1.0)
    assert ok is True
    assert items_dur["body_cloak_durability"] == 99.0
    assert items_dur["body_cloak_broken"] is False

    # Read helpers must NOT mutate caller dict on expired item
    expired = {"equipped_head": "hat_helmet", "hat_helmet_expires": now - 10}
    assert get_equipped_gear(expired, current_time=now)["head"] is None
    assert "equipped_head" in expired
    stats_exp = get_wardrobe_total_stats(expired, current_time=now)
    assert stats_exp["total_defense"] == 0
    assert "equipped_head" in expired

    # Missing _expires when _is_permanent is False must NOT count as permanently active
    missing_exp = {"equipped_head": "hat_helmet"}
    assert get_equipped_gear(missing_exp, current_time=now)["head"] is None
    assert get_wardrobe_total_stats(missing_exp, current_time=now)["total_defense"] == 0


# =============================================================================
# 6. COMBAT MODERATION ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_combat_bail_atomicity_and_refund_ledger(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    attacker, target, payer = 950001, 950002, 950003
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 10000.0)", (attacker,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 1000.0)", (target,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 10000.0)", (payer,))

    sess_id = "wave6bail1"
    active_combat_appeals[sess_id] = CombatAppealSession(
        session_id=sess_id,
        board_id="b",
        attacker_id=attacker,
        target_id=target,
        weapon_type="partyvan",
        duration_sec=600,
        created_ts=time.time(),
    )
    fund_before = await common.database.get_abu_fund_total(db)
    cb = _make_cb(payer, f"cbail:{sess_id}")

    with (
        patch("combat_moderation_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("main.deduct_user_global_balance", new=common.database.deduct_user_global_balance),
        patch("main.add_user_global_balance", new=common.database.add_user_global_balance),
        patch("main.remove_regular_mute", new=AsyncMock()),
    ):
        await callback_combat_bail(cb)

    fund_after = await common.database.get_abu_fund_total(db)
    assert fund_after > fund_before
    async with db.execute(
        "SELECT category, amount FROM UserTransactions WHERE user_id = ? AND category = 'bail'",
        (payer,),
    ) as cur:
        tx = await cur.fetchone()
    assert tx is not None
    assert tx[1] < 0

    # Refund ledger entry when appeal completes mid-bail
    sess_id2 = "wave6bail2"
    sess2 = CombatAppealSession(
        session_id=sess_id2,
        board_id="b",
        attacker_id=attacker,
        target_id=target,
        weapon_type="partyvan",
        duration_sec=600,
        created_ts=time.time(),
    )
    active_combat_appeals[sess_id2] = sess2

    async def _deduct_then_appeal(conn, uid, b_id, amt):
        res = await common.database.deduct_user_global_balance(conn, uid, b_id, amt)
        sess2.is_appealed = True
        return res

    cb2 = _make_cb(payer, f"cbail:{sess_id2}")
    with (
        patch("combat_moderation_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("main.deduct_user_global_balance", new=AsyncMock(side_effect=_deduct_then_appeal)),
        patch("main.add_user_global_balance", new=common.database.add_user_global_balance),
        patch("main.remove_regular_mute", new=AsyncMock()),
    ):
        await callback_combat_bail(cb2)

    async with db.execute(
        "SELECT category, amount FROM UserTransactions WHERE user_id = ? AND category = 'bail_refund'",
        (payer,),
    ) as cur:
        rtx = await cur.fetchone()
    assert rtx is not None
    assert rtx[1] > 0


# =============================================================================
# 7. ECONOMY EXTENSION
# =============================================================================

@pytest.mark.asyncio
async def test_economy_extension_owner_mute_and_heist_shared_client(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    owner, intruder = 960001, 960002
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, '{}')", (owner,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, '{}')", (intruder,))

    # Non-owner blocked on cb_work_action and cb_work_claim_quests
    cb_w = _make_cb(intruder, "work_bottles")
    with patch("economy_extension.get_pool", new=AsyncMock(return_value=db)):
        await cb_work_action(cb_w, board_id="b", original_user_id=owner)
    assert "чужое меню" in cb_w.answer.call_args.args[0].lower()

    cb_q = _make_cb(intruder, "work_claim_quests")
    with patch("economy_extension.get_pool", new=AsyncMock(return_value=db)):
        await cb_work_claim_quests(cb_q, board_id="b", original_user_id=owner)
    assert "чужое меню" in cb_q.answer.call_args.args[0].lower()

    # Shadow-muted owner gets silent answer on cb_work_action
    cb_sm = _make_cb(owner, "work_bottles")
    with (
        patch("economy_extension.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=True)),
    ):
        await cb_work_action(cb_sm, board_id="b", original_user_id=owner)
    cb_sm.answer.assert_called_once()
    assert cb_sm.answer.call_args.args == ()

    # cmd_heist reuses get_shared_http_client and HTML-escapes narrative
    robber, victim = 960010, 960011
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 1000.0, 100, ?)",
        (robber, json.dumps({"knife_gun": True})),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 2000.0, 100, '{}')",
        (victim,),
    )
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps({"score": 0.9, "narrative": "<script>xss</script> win!"})}}]
    }
    fake_client = MagicMock()
    fake_client.post = AsyncMock(return_value=fake_resp)

    reply_stub = SimpleNamespace(message_id=55)
    msg_h = _make_msg(robber, "/ai_heist steal silently", reply_to=reply_stub)
    with (
        patch("economy_extension.get_pool", new=AsyncMock(return_value=db)),
        patch("economy_extension.get_reply_target", new=AsyncMock(return_value=victim)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.is_admin", return_value=False),
        patch("summarize.get_shared_http_client", return_value=fake_client),
        patch.dict("os.environ", {"GROQ_API_KEY": "test-key"}),
    ):
        await cmd_heist(msg_h, board_id="b")

    fake_client.post.assert_called_once()
    last_reply = msg_h.reply.call_args.args[0]
    assert "<script>" not in last_reply
    assert "&lt;script&gt;xss&lt;/script&gt;" in last_reply
