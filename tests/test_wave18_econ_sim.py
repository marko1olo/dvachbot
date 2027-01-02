# -*- coding: utf-8 -*-
"""Wave 18 regression tests: all 4 flash auction rewards, copy truth, group owner guard, multi-charge extinguisher."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import auction_engine
import daily_abu_airdrop_engine
import market_engine
import whale_economy_engine
from common.bot_helpers import record_menu_owner


@pytest.mark.asyncio
async def test_all_four_flash_auction_lots_grant_real_rewards_and_burn_100pct(isolated_test_db):
    db = isolated_test_db
    for idx, (lot_type, title, desc, start_price, min_step) in enumerate(daily_abu_airdrop_engine.AUTO_AUCTION_LOTS, 1):
        uid = 918000 + idx
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 50000.0, '{}')",
            (uid,),
        )
        auc_id = await whale_economy_engine.create_auction(
            db=db,
            lot_type=lot_type,
            title=title,
            description=desc,
            start_price=start_price,
            min_bid_step=min_step,
            duration_sec=daily_abu_airdrop_engine.AUTO_AUCTION_DURATION_SEC,
            board_id="b",
        )
        bid_res = await whale_economy_engine.place_auction_bid(db, auc_id, uid, f"Anon{idx}", start_price, "b")
        assert bid_res["ok"] is True, f"bid failed for {lot_type}: {bid_res}"

        # Fast-forward past ends_at (including anti-snipe)
        await db.execute("UPDATE Auctions SET ends_at = ? WHERE id = ?", (time.time() - 10.0, auc_id))

    fund_before = 0.0
    async with db.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund'") as c:
        row = await c.fetchone()
        if row and row[0]:
            fund_before = float(row[0])

    finished = await whale_economy_engine.finish_active_auctions(db)
    assert len(finished) == 4
    expected_burn = sum(float(x[3]) for x in daily_abu_airdrop_engine.AUTO_AUCTION_LOTS)

    async with db.execute("SELECT value FROM GlobalStats WHERE key='abu_yacht_fund'") as c:
        fund_after = float((await c.fetchone())[0])
    assert fund_after - fund_before == pytest.approx(expected_burn, abs=0.01)

    for idx, (lot_type, *_rest) in enumerate(daily_abu_airdrop_engine.AUTO_AUCTION_LOTS, 1):
        uid = 918000 + idx
        async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as c:
            ai = json.loads((await c.fetchone())[0])
        if lot_type == "cyberchad_hit":
            assert ai.get("cyberchad_hit_vouchers") == 1
        elif lot_type == "extinguisher_pack":
            assert ai.get("extinguisher_obep") is True
            assert ai.get("extinguisher_obep_charges") == 3
        elif lot_type == "lootbox_bundle":
            assert ai.get("lootbox_gold") == 3
            assert ai.get("lootbox_trash") == 5
        elif lot_type == "diplomatic_passport":
            assert ai.get("diplomatic_passport") is True
            assert ai.get("diplomatic_passport_until", 0) > time.time() + 71 * 3600


def test_flash_auction_copy_matches_real_grants_and_3h_cadence():
    by_type = {t[0]: t for t in daily_abu_airdrop_engine.AUTO_AUCTION_LOTS}
    _, title, desc, *_ = by_type["lootbox_bundle"]
    assert "3× Сейф + 5× Пакет" in title
    assert "Три Золотых Сейфа" in desc and "пять Мусорных Пакетов" in desc

    pub_empty = auction_engine.format_auction_public_announcement({
        "auction_id": 99, "lot_type": "extinguisher_pack", "title": "ОБЭП", "winning_bid": 0.0, "winner_id": None,
    })
    assert "3 ч." in pub_empty
    assert "суточный лот" not in pub_empty.lower()


@pytest.mark.asyncio
async def test_market_sell_wizard_blocks_stranger_in_group_chat():
    owner_id = 918100
    stranger_id = 918101
    chat_id = -100123456
    msg_id = 555
    record_menu_owner(chat_id, msg_id, owner_id)

    def _make_group_cb(uid: int, data: str):
        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=uid)
        cb.data = data
        cb.answer = AsyncMock()
        cb.message = MagicMock()
        cb.message.chat = SimpleNamespace(id=chat_id, type="supergroup")
        cb.message.message_id = msg_id
        cb.message.reply_to_message = None
        return cb

    for handler, data in (
        (market_engine.cb_market_sell_menu, "market_sell_menu"),
        (market_engine.cb_market_sell_item, "market_sell_item:knife"),
        (market_engine.cb_market_do_sell, "market_do_sell:knife:210"),
    ):
        cb_stranger = _make_group_cb(stranger_id, data)
        with patch("market_engine._render_market_view", AsyncMock()) as mock_render:
            await handler(cb_stranger, board_id="b")
        mock_render.assert_not_awaited()
        cb_stranger.answer.assert_awaited()
        assert "не твоё" in str(cb_stranger.answer.call_args).lower()


@pytest.mark.asyncio
async def test_market_multicharge_extinguisher_presets_and_lot_display(isolated_test_db):
    db = isolated_test_db
    seller_id = 918200
    await market_engine.ensure_market_schema(db)
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 5000.0, ?)",
        (seller_id, json.dumps({"extinguisher_obep": True, "extinguisher_obep_charges": 3})),
    )

    # Sell menu must scale reference price for 3 charges (3 * 1200 = 3600 -> 1800 / 2520 / 3240)
    cb_sell = MagicMock()
    cb_sell.from_user = SimpleNamespace(id=seller_id)
    cb_sell.data = "market_sell_item:extinguisher_obep"
    cb_sell.answer = AsyncMock()
    cb_sell.message = MagicMock()
    cb_sell.message.chat = SimpleNamespace(id=seller_id, type="private")
    cb_sell.message.message_id = 777
    captured = {}

    async def _cap(_t, text, kb, category="market", prefer_banner=True):
        captured["text"] = text
        captured["kb"] = kb

    with patch("market_engine.get_pool", AsyncMock(return_value=db)), \
         patch("market_engine._render_market_view", side_effect=_cap):
        await market_engine.cb_market_sell_item(cb_sell, board_id="b")

    assert "ВСЕ <b>3 зар.</b>" in captured["text"]
    cbs = [b.callback_data for r in captured["kb"].inline_keyboard for b in r]
    assert "market_do_sell:extinguisher_obep:1800" in cbs
    assert "market_do_sell:extinguisher_obep:2520" in cbs
    assert "market_do_sell:extinguisher_obep:3240" in cbs

    # Create listing and verify cb_market_lot displays charges count
    ok, listing, err = await market_engine.create_market_listing(db, seller_id, "b", "extinguisher_obep", 2520.0)
    assert ok is True, err
    lot_id = listing["id"]

    cb_lot = MagicMock()
    cb_lot.from_user = SimpleNamespace(id=918201)
    cb_lot.data = f"market_lot:{lot_id}:weapon:price_asc:1"
    cb_lot.answer = AsyncMock()
    captured_lot = {}

    async def _cap_lot(_t, text, kb, category="market", prefer_banner=True):
        captured_lot["text"] = text

    with patch("market_engine.get_pool", AsyncMock(return_value=db)), \
         patch("market_engine._render_market_view", side_effect=_cap_lot):
        await market_engine.cb_market_lot(cb_lot, board_id="b")

    assert "Зарядов:</b> <code>3 шт.</code>" in captured_lot["text"]
