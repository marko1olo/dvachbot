# -*- coding: utf-8 -*-
"""
Wave 29 Whale Economy, Auction & Daily Quests Cohesion Tests:
1. whale_economy_engine: corrupt winner JSON sets reward_skipped_reason,
   place_auction_bid rejects bool and returns min_bid_step + bid_too_low metadata,
   buy_whale_safe bank hint, execute_oligarch_raid cross-board defense & corrupt/0-charge safety.
2. auction_engine: cmd_bid/cmd_whale_safe cross-link error keyboards,
   stale quick-bid button refresh, raid push total wealth (wallet + bank) & honest per-worker share,
   cb_raid_join mute/shadow-mute guards & defense/crew notifications, bid debounce pruning.
3. common.daily_quests_engine: corrupt non-dict/empty quests recovery, invalid count safety,
   reward_cash cap tamper protection, ready hint, caption length < 1024, valid wardrobe/ref routes.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import types

import auction_engine
import common.daily_quests_engine as dqe
import common.database
import whale_economy_engine
from common.anon_identity import get_anon_id


def _extract_callbacks(kb) -> list[str]:
    return [
        btn.callback_data
        for row in kb.inline_keyboard
        for btn in row
        if getattr(btn, "callback_data", None)
    ]


def _make_cb(user_id: int, data: str, *, reply_markup=None):
    cb = MagicMock(spec=types.CallbackQuery)
    cb.id = f"cb_{user_id}_{data}"
    cb.from_user = SimpleNamespace(id=user_id)
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock()
    msg = MagicMock(spec=types.Message)
    msg.message_id = 555
    msg.chat = MagicMock(id=user_id, type="private")
    msg.photo = None
    msg.caption = None
    msg.reply_markup = reply_markup
    msg.edit_text = AsyncMock()
    msg.edit_caption = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    cb.message = msg
    return cb


def _make_msg(user_id: int, text: str, *, board_id: str = "b", reply_to=None):
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=user_id, is_bot=False)
    msg.chat = SimpleNamespace(id=user_id, type="private")
    msg.text = text
    msg.board_id = board_id
    msg.reply_to_message = reply_to
    msg.bot = MagicMock()
    msg.bot.send_message = AsyncMock()
    msg.reply = AsyncMock()
    return msg


async def _ensure_bank_table(db) -> None:
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS BankDeposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            board_id TEXT NOT NULL DEFAULT 'b',
            tier_id TEXT NOT NULL DEFAULT 'sych',
            principal REAL NOT NULL,
            accrued_interest REAL NOT NULL DEFAULT 0.0,
            daily_rate REAL NOT NULL DEFAULT 0.005,
            created_at REAL NOT NULL,
            locked_until REAL NOT NULL DEFAULT 0.0,
            last_accrual_at REAL,
            status TEXT NOT NULL DEFAULT 'active'
        )
        """
    )


async def _ensure_boards(db) -> None:
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('b', 'Бред'), ('po', 'Политика')")


# =============================================================================
# 1. WHALE ECONOMY ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_finish_active_auctions_marks_corrupt_winner_skipped_and_skips_dm(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    await whale_economy_engine.ensure_auction_schema(db)
    now = time.time()
    bad_uid = 929001
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0.0, '{bad')",
        (bad_uid,),
    )
    await db.execute(
        """
        INSERT INTO Auctions (
            lot_type, title, description, start_price, min_bid_step, current_bid,
            current_winner_id, current_winner_name, board_id, status, starts_at, ends_at, created_at
        ) VALUES ('cyberchad_hit', 'Hit Lot', 'desc', 2000.0, 250.0, 3000.0, ?, 'Anon', 'b', 'active', ?, ?, ?)
        """,
        (bad_uid, now - 3600, now - 10, now - 3600),
    )
    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock()
    fund_before = await common.database.get_abu_fund_total(db)

    with (
        patch("common.database.create_post", new=AsyncMock(return_value=1)),
        patch("common.database.update_post_content", new=AsyncMock()),
        patch("post_helpers.format_header", new=AsyncMock(return_value="[H]")),
        patch("shared_state.enqueue_board_message", new=AsyncMock(return_value=True)),
    ):
        finished = await whale_economy_engine.finish_active_auctions(db, bots={"b": mock_bot})

    assert len(finished) == 1
    assert finished[0]["reward_skipped_reason"] == "corrupt_active_items"
    assert await common.database.get_abu_fund_total(db) == fund_before + 3000.0
    # Celebratory "reward granted" DM must NOT be sent when JSON was corrupt
    mock_bot.send_message.assert_not_awaited()
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (bad_uid,)
    ) as cur:
        assert (await cur.fetchone())[0] == "{bad"


@pytest.mark.asyncio
async def test_buy_whale_safe_insufficient_includes_bank_hint_and_kb(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    await _ensure_bank_table(db)
    uid = 929002
    now = time.time()
    await common.database.add_user_global_balance(db, uid, "b", 1000.0)
    await db.execute(
        "INSERT INTO BankDeposits (user_id, board_id, tier_id, principal, accrued_interest, daily_rate, created_at, locked_until, last_accrual_at, status) "
        "VALUES (?, 'b', 'sych', 200000.0, 0.0, 0.005, ?, 0.0, ?, 'active')",
        (uid, now, now),
    )
    res = await whale_economy_engine.buy_whale_safe(db, uid, "b")
    assert res["ok"] is False
    assert res["needed"] == 50000
    assert res["deficit"] == 49000
    assert res["bank_balance"] == 200000
    assert "/bank" in res["error"]

    msg = _make_msg(uid, "/whale_safe")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
    ):
        await auction_engine.cmd_whale_safe(msg, board_id="b")
    assert "/bank" in msg.reply.call_args.args[0]
    cbs = set(_extract_callbacks(msg.reply.call_args.kwargs["reply_markup"]))
    assert {"auc_page:1", "bank_main_hub", "market_main_hub", "work_main_hub", "menu_main"}.issubset(cbs)


@pytest.mark.asyncio
async def test_place_auction_bid_rejects_bool_and_returns_metadata(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    await whale_economy_engine.ensure_auction_schema(db)
    auc_id = await whale_economy_engine.create_auction(db, "lootbox_bundle", "Pack", "d", 2000.0, 500.0, 3600.0, "b")
    uid1, uid2 = 929010, 929011
    await common.database.add_user_global_balance(db, uid1, "b", 10000.0)
    await common.database.add_user_global_balance(db, uid2, "b", 10000.0)

    assert (await whale_economy_engine.place_auction_bid(db, True, uid1, "A", 2000.0))["ok"] is False
    assert (await whale_economy_engine.place_auction_bid(db, auc_id, uid1, "A", True))["ok"] is False

    r1 = await whale_economy_engine.place_auction_bid(db, auc_id, uid1, "A", 2000.0)
    assert r1["ok"] is True and r1["min_bid_step"] == 500.0

    r_low = await whale_economy_engine.place_auction_bid(db, auc_id, uid2, "B", 2200.0)
    assert r_low["ok"] is False
    assert r_low["code"] == "bid_too_low"
    assert r_low["min_required"] == 2500.0
    assert r_low["min_bid_step"] == 500.0


@pytest.mark.asyncio
async def test_execute_oligarch_raid_corrupt_dp_zero_charge_and_cross_board_defense(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    now = time.time()
    oligarch = 929100
    workers = [929101, 929102, 929103, 929104, 929105]
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'b', 500000.0, 50, 0, ?)",
        (oligarch, json.dumps({"diplomatic_passport_until": "corrupt_ts", "extinguisher_obep": True, "extinguisher_obep_charges": 0})),
    )
    for w in workers:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'b', 100.0, 40, 0, '{}')",
            (w,),
        )

    # Corrupt dp_until must NOT crash; 0-charge extinguisher must NOT block raid (and gets cleared)
    res_ok = await whale_economy_engine.execute_oligarch_raid(db, workers, target_id=oligarch, board_id="b")
    assert res_ok["ok"] is True
    assert res_ok["confiscated"] == 50000.0
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (oligarch,)
    ) as cur:
        cleaned = json.loads((await cur.fetchone())[0])
        assert "extinguisher_obep" not in cleaned

    # Cross-board diplomatic passport on 'po' blocks raid triggered on 'b'
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'po', 0.0, 0, 0, ?)",
        (oligarch, json.dumps({"diplomatic_passport": True, "diplomatic_passport_until": now + 3600})),
    )
    res_dp = await whale_economy_engine.execute_oligarch_raid(db, workers, target_id=oligarch, board_id="b")
    assert res_dp["ok"] is False and res_dp["blocked"] is True
    assert res_dp["defense_used"] == "diplomatic_passport"


# =============================================================================
# 2. AUCTION ENGINE
# =============================================================================

@pytest.mark.asyncio
async def test_stale_quick_bid_refreshes_listing_and_cmd_bid_error_has_crosslinks(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    await whale_economy_engine.ensure_auction_schema(db)
    auc_id = await whale_economy_engine.create_auction(db, "cyberchad_hit", "Hit", "d", 2000.0, 500.0, 3600.0, "b")
    leader, late_bidder, broke_bidder = 929201, 929202, 929203
    for u, bal in ((leader, 20000.0), (late_bidder, 20000.0), (broke_bidder, 100.0)):
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', ?, 'active', 0, '{}')",
            (u, bal),
        )
    await whale_economy_engine.place_auction_bid(db, auc_id, leader, "L", 3000.0, "b")
    auction_engine.user_bid_last_action.clear()

    stale_kb = auction_engine.build_auction_list_kb(1, 1, page_auctions=[{
        "id": auc_id, "start_price": 2000.0, "current_bid": 2000.0, "min_bid_step": 500.0, "current_winner_id": None,
    }])
    cb_stale = _make_cb(late_bidder, f"auc:quick_bid:{auc_id}:2500", reply_markup=stale_kb)
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
    ):
        await auction_engine.cb_auction_quick_bid(cb_stale, board_id="b")

    assert "Слишком маленькая ставка" in cb_stale.answer.call_args.args[0]
    cb_stale.message.edit_text.assert_awaited_once()
    assert "3 000 ₪" in cb_stale.message.edit_text.call_args.kwargs["text"]
    assert "3500" in cb_stale.message.edit_text.call_args.kwargs["text"]

    # cmd_bid accepts board_id kwarg and returns navigation keyboard when broke
    msg = _make_msg(broke_bidder, f"/bid {auc_id} 3500")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
    ):
        await auction_engine.cmd_bid(msg, board_id="b")
    cbs = set(_extract_callbacks(msg.reply.call_args.kwargs["reply_markup"]))
    assert {"auc_page:1", "bank_main_hub", "work_main_hub", "menu_main"}.issubset(cbs)


@pytest.mark.asyncio
async def test_raid_push_uses_bank_wealth_honest_loot_and_cb_raid_join_mute_guard(isolated_test_db):
    db = isolated_test_db
    await _ensure_boards(db)
    await _ensure_bank_table(db)
    now = time.time()
    initiator, oligarch, muted_w, w2, w3 = 929301, 929302, 929303, 929304, 929305
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'b', 500.0, 30, 0, '{}')",
        (initiator,),
    )
    # Oligarch keeps only 100 ₪ in wallet and 300,000 ₪ in bank deposit
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'b', 100.0, 50, 0, ?)",
        (oligarch, json.dumps({"extinguisher_obep": True, "extinguisher_obep_charges": 2})),
    )
    await db.execute(
        "INSERT INTO BankDeposits (user_id, board_id, tier_id, principal, accrued_interest, daily_rate, created_at, locked_until, last_accrual_at, status) "
        "VALUES (?, 'b', 'sych', 300000.0, 0.0, 0.005, ?, 0.0, ?, 'active')",
        (oligarch, now, now),
    )
    for w in (muted_w, w2, w3):
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'b', 500.0, 30, 0, '{}')",
            (w,),
        )

    auction_engine._ACTIVE_RAIDS.clear()
    mock_push = AsyncMock(return_value=1)

    def _close_coro(coro, **_kw):
        if hasattr(coro, "close"):
            coro.close()
        return MagicMock()

    msg = _make_msg(initiator, "/raid_oligarch")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("auction_engine.spawn_task", side_effect=_close_coro),
        patch("event_push_engine.push_raid_oligarch", new=mock_push),
    ):
        await auction_engine.cmd_raid_oligarch(msg, board_id="b")

    # Auto-target push sees full 300,100 ₪ wealth and honest per-worker share (300100*0.1*0.3/3 = 3001)
    mock_push.assert_called_once()
    kw = mock_push.call_args.kwargs
    assert kw["oligarch_balance"] == 300100
    assert kw["potential_loot"] == 3001
    assert kw["oligarch_anon_id"] == get_anon_id(oligarch)
    assert kw["reply_markup"].inline_keyboard[0][0].callback_data.startswith("raid_join_")
    assert {"bank_main_hub", "auc_page:1", "menu_main"}.issubset(set(_extract_callbacks(kw["reply_markup"])))

    raid_id = next(iter(auction_engine._ACTIVE_RAIDS.keys()))

    # Muted user blocked from joining raid via inline button
    cb_muted = _make_cb(muted_w, f"raid_join_{raid_id}")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=True)),
    ):
        await auction_engine.cb_raid_join(cb_muted)
    assert "Замученным" in cb_muted.answer.call_args.args[0]
    assert muted_w not in auction_engine._ACTIVE_RAIDS[raid_id]["voters"]

    # Shadow-muted user gets silent ack and is NOT added
    cb_sm = _make_cb(muted_w, f"raid_join_{raid_id}")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=True),
    ):
        await auction_engine.cb_raid_join(cb_sm)
    assert cb_sm.answer.call_args.args == ()
    assert muted_w not in auction_engine._ACTIVE_RAIDS[raid_id]["voters"]

    # Complete 3/3 -> oligarch extinguisher blocks raid and notifies BOTH oligarch & fellow crew
    cb_w2 = _make_cb(w2, f"raid_join_{raid_id}")
    cb_w3 = _make_cb(w3, f"raid_join_{raid_id}")
    with (
        patch("auction_engine.get_pool", new=AsyncMock(return_value=db)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
    ):
        await auction_engine.cb_raid_join(cb_w2)
        await auction_engine.cb_raid_join(cb_w3)

    assert raid_id not in auction_engine._ACTIVE_RAIDS
    sent_targets = [c.args[0] for c in cb_w3.bot.send_message.await_args_list]
    assert oligarch in sent_targets
    assert initiator in sent_targets
    assert w2 in sent_targets


# =============================================================================
# 3. DAILY QUESTS ENGINE
# =============================================================================

def test_daily_quests_hardening_ready_hint_caption_limit_and_routes():
    ts = 1788700000
    today = dqe._get_current_date_str(ts)

    # Corrupt non-dict and empty list must recover cleanly without AttributeError
    for bad_dq in ("corrupt", 123, ["x"], {"date": today, "quests": []}):
        items = {"daily_quests": bad_dq}
        dq = dqe.get_or_create_daily_quests(items, now=ts)
        assert dq["date"] == today
        assert len(dq["quests"]) == 3

    # Invalid counts must be ignored (no rollback, no TypeError)
    items = {}
    assert dqe.record_quest_progress(items, "work", count=-5, now=ts) is False
    assert dqe.record_quest_progress(items, "work", count=True, now=ts) is False  # type: ignore[arg-type]
    assert dqe.record_quest_progress(items, "work", count=float("nan"), now=ts) is False  # type: ignore[arg-type]
    assert dqe.format_quests_ready_hint(items, now=ts) == ""

    # Complete all 3 quests -> ready hint appears, caption fits under 1024 chars
    dqe.record_quest_progress(items, "work", count=2, now=ts)
    dqe.record_quest_progress(items, "risk_action", count=1, now=ts)
    hint = dqe.format_quests_ready_hint(items, now=ts)
    assert "7,500 ₪" in hint and "/work" in hint

    txt, can_claim = dqe.render_quests_text(items, now=ts)
    assert can_claim is True
    assert len(txt) < 1024

    cbs = set(_extract_callbacks(dqe.build_quests_keyboard(items, now=ts)))
    assert {
        "work_claim_quests", "market_main_hub", "auc_page:1", "bet:hub",
        "court:info", "wardrobe_dressing_room", "prof_ref", "bank_main_hub", "work_refresh",
    }.issubset(cbs)

    # Tampered reward_cash is capped at DAILY_REWARD_CASH
    items["daily_quests"]["reward_cash"] = 999_999_999
    ok, cash, _msg, item = dqe.claim_daily_quests_reward(items, now=ts)
    assert ok is True and cash == dqe.DAILY_REWARD_CASH and item == dqe.DAILY_REWARD_ITEM
    assert dqe.format_quests_ready_hint(items, now=ts) == ""
