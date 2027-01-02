# -*- coding: utf-8 -*-
"""Wave 19 regression tests: lootbox_bundle pricing, auction banned/deleted/isolated edge cases, market escrow charge/durability guards."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import auction_engine
import daily_abu_airdrop_engine
import market_engine
import whale_economy_engine
from common.anon_identity import get_anon_id


def test_lootbox_bundle_flash_price_is_below_shop_retail():
    by_type = {t[0]: t for t in daily_abu_airdrop_engine.AUTO_AUCTION_LOTS}
    _, title, desc, start_price, min_step = by_type["lootbox_bundle"]
    assert start_price == 1_800.0
    assert min_step == 200.0
    shop_retail = 3 * 500 + 5 * 150  # 2,250 ₪
    assert start_price < shop_retail
    assert round((1.0 - start_price / shop_retail) * 100.0, 1) == 20.0
    assert "3× Сейф + 5× Пакет" in title
    assert "Три Золотых Сейфа" in desc and "пять Мусорных Пакетов" in desc


@pytest.mark.asyncio
async def test_finish_auction_deleted_and_banned_winner_burns_without_grant_or_ghost_row(isolated_test_db):
    db = isolated_test_db
    deleted_uid = 919001
    banned_uid = 919002

    # Banned user exists with status='banned'; deleted_uid has NO row in Users at all.
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, status, active_items) VALUES (?, 'b', 0.0, 'banned', '{}')",
        (banned_uid,),
    )
    auc_del = await whale_economy_engine.create_auction(
        db, "lootbox_bundle", "Del Lot", "desc", 1800.0, 200.0, 3600.0, "b"
    )
    auc_ban = await whale_economy_engine.create_auction(
        db, "diplomatic_passport", "Ban Lot", "desc", 5000.0, 500.0, 3600.0, "b"
    )
    await db.execute(
        "UPDATE Auctions SET current_bid = 2000.0, current_winner_id = ?, current_winner_name = 'Ghost', ends_at = ? WHERE id = ?",
        (deleted_uid, time.time() - 10.0, auc_del),
    )
    await db.execute(
        "UPDATE Auctions SET current_bid = 5500.0, current_winner_id = ?, current_winner_name = 'Banned', ends_at = ? WHERE id = ?",
        (banned_uid, time.time() - 10.0, auc_ban),
    )

    fund_before = 0.0
    async with db.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund'") as c:
        row = await c.fetchone()
        if row and row[0]:
            fund_before = float(row[0])

    finished = await whale_economy_engine.finish_active_auctions(db)
    assert len(finished) == 2
    by_id = {a["auction_id"]: a for a in finished}
    assert by_id[auc_del]["reward_skipped_reason"] == "winner_deleted"
    assert by_id[auc_ban]["reward_skipped_reason"] == "winner_banned"

    # 100% of both escrowed bids burned
    async with db.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund'") as c:
        fund_after = float((await c.fetchone())[0])
    assert fund_after - fund_before == pytest.approx(7500.0, abs=0.01)

    # Deleted user must NOT be resurrected in Users
    async with db.execute("SELECT COUNT(*) FROM Users WHERE user_id = ?", (deleted_uid,)) as c:
        assert (await c.fetchone())[0] == 0

    # Banned user must NOT receive diplomatic_passport
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ?", (banned_uid,)) as c:
        ai_ban = json.loads((await c.fetchone())[0])
    assert not ai_ban.get("diplomatic_passport")

    # Completion dispatcher skips DMs for skipped rewards
    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock()
    with patch("common.database.create_post", AsyncMock(return_value=None)):
        stats = await auction_engine.dispatch_auction_completion_notifications({"b": mock_bot}, finished, db=db)
    assert stats["dm_sent"] == 0
    mock_bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_cmd_bid_and_finish_mask_isolated_previous_winner_tag(isolated_test_db):
    db = isolated_test_db
    iso_prev = 919010
    challenger = 919011
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', 50000.0, 'active', 1, '{}')",
        (iso_prev,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', 50000.0, 'active', 0, '{}')",
        (challenger,),
    )
    auc_id = await whale_economy_engine.create_auction(
        db, "cyberchad_hit", "Hit Lot", "desc", 2000.0, 250.0, 10800.0, "b"
    )
    # Seed iso_prev as current leader
    await db.execute(
        "UPDATE Auctions SET current_bid = 2000.0, current_winner_id = ?, current_winner_name = ? WHERE id = ?",
        (iso_prev, f"Анон [{get_anon_id(iso_prev)}]", auc_id),
    )

    msg = MagicMock()
    msg.board_id = "b"
    msg.from_user = SimpleNamespace(id=challenger)
    msg.text = f"/bid {auc_id} 2250"
    msg.reply = AsyncMock()
    msg.bot = MagicMock(send_message=AsyncMock())

    auction_engine.user_bid_last_action.clear()
    with patch("auction_engine.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        await auction_engine.cmd_bid(msg)

    reply_text = msg.reply.call_args[0][0]
    assert get_anon_id(iso_prev) not in reply_text
    assert "Бывшему лидеру <b>Анон</b>" in reply_text


@pytest.mark.asyncio
async def test_buy_whale_safe_rejects_insufficient_balance_atomically(isolated_test_db):
    db = isolated_test_db
    uid = 919020
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, status, active_items) VALUES (?, 'b', 1000.0, 'active', '{}')",
        (uid,),
    )
    fund_before = 0.0
    async with db.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund'") as c:
        row = await c.fetchone()
        if row and row[0]:
            fund_before = float(row[0])

    res = await whale_economy_engine.buy_whale_safe(db, uid, "b")
    assert res["ok"] is False
    assert "Недостаточно шекелей" in res["error"]

    async with db.execute("SELECT balance, active_items FROM Users WHERE user_id = ?", (uid,)) as c:
        bal, raw_ai = await c.fetchone()
    assert bal == pytest.approx(1000.0)
    assert json.loads(raw_ai).get("whale_safes_opened_today", 0) == 0

    async with db.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund'") as c:
        row = await c.fetchone()
        fund_after = float(row[0]) if row and row[0] else 0.0
    assert fund_after == pytest.approx(fund_before)


@pytest.mark.asyncio
async def test_market_extinguisher_zero_and_corrupt_charges_cannot_mint(isolated_test_db):
    db = isolated_test_db
    for bad_val in (0, -2, False, "abc", float("nan")):
        items = {"extinguisher_obep": True, "extinguisher_obep_charges": bad_val}
        ok, meta, err = market_engine.extract_item_for_escrow(items, "extinguisher_obep", "weapon")
        assert ok is False, f"unexpected success for {bad_val!r}: {meta}"
        assert "extinguisher_obep" not in items
        assert "extinguisher_obep_charges" not in items

        sellable = market_engine.get_user_sellable_items_list({"extinguisher_obep": True, "extinguisher_obep_charges": bad_val})
        assert all(sid != "extinguisher_obep" for sid, *_ in sellable)

        restored = market_engine.restore_item_to_active_items({}, "extinguisher_obep", "weapon", {"charges": bad_val})
        assert "extinguisher_obep" not in restored

    # cb_market_sell_item rejects 0-charge extinguisher with alert
    uid = 919030
    await market_engine.ensure_market_schema(db)
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, ?)",
        (uid, json.dumps({"extinguisher_obep": True, "extinguisher_obep_charges": 0})),
    )
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=uid)
    cb.data = "market_sell_item:extinguisher_obep"
    cb.answer = AsyncMock()
    cb.message = MagicMock(chat=SimpleNamespace(id=uid, type="private"), message_id=1)
    with patch("market_engine.get_pool", AsyncMock(return_value=db)), \
         patch("market_engine._render_market_view", AsyncMock()) as mock_render:
        await market_engine.cb_market_sell_item(cb, board_id="b")
    mock_render.assert_not_awaited()
    assert "0 зарядов" in str(cb.answer.call_args)

    # Multi-charge conservation across escrow -> expire_stale_market_listings -> repeat cancel blocked
    uid2 = 919031
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, ?)",
        (uid2, json.dumps({"extinguisher_obep": True, "extinguisher_obep_charges": 3})),
    )
    ok, listing, err = await market_engine.create_market_listing(db, uid2, "b", "extinguisher_obep", 2520.0)
    assert ok is True, err
    lot_id = listing["id"]
    await db.execute("UPDATE MarketListings SET created_at = ? WHERE id = ?", (time.time() - 40 * 86400, lot_id))

    exp_res = await market_engine.expire_stale_market_listings(db, ttl_days=30.0)
    assert exp_res["returned"] == 1
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ?", (uid2,)) as c:
        ai_after = json.loads((await c.fetchone())[0])
    assert ai_after["extinguisher_obep"] is True
    assert ai_after["extinguisher_obep_charges"] == 3

    ok_dup, _, _ = await market_engine.cancel_market_listing(db, lot_id, uid2, "b")
    assert ok_dup is False


def test_market_broken_clothing_rejected():
    items = {
        "owned_hat_helmet": True,
        "hat_helmet_is_permanent": True,
        "hat_helmet_durability": 0.0,
        "hat_helmet_broken": True,
    }
    ok, _, err = market_engine.extract_item_for_escrow(items, "hat_helmet", "clothing")
    assert ok is False
    assert "сломанную" in err.lower()
