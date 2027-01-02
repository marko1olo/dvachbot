# -*- coding: utf-8 -*-
"""
Wave 25 regression & cohesion tests:
1. Daily quests SSOT, flyers->risk_action fix, cross-board merge on side hustles,
   cb_work_quests ownership/quiet refresh, and post-claim lootbox + hub navigation.
2. common.work_engine energy=0 copy fix & cross-link helper.
3. stats_hub_router live activity counts (no user_id / isolated-tag leaks),
   missing msg/chat/from_user safety, and message-is-not-modified quiet handling.
4. auction_engine 1-tap outbid raise buttons, live listing refresh on quick_bid,
   empty-state guidance, raid isolation masking, and callback-route integrity.
"""

import json
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import types
from aiogram.exceptions import TelegramBadRequest

import auction_engine
import battle_engine
import bet_engine
import common.bot_helpers as bot_helpers
import common.daily_quests_engine as dqe
import common.database as db_mod
import common.work_engine as work_engine
import court_engine
import economy_extension
import shared_state
import stats_hub_router
import whale_economy_engine
from common.anon_identity import get_anon_id


def _make_cb(user_id: int, data: str, *, is_photo: bool = False, reply_markup=None):
    cb = MagicMock(spec=types.CallbackQuery)
    cb.id = f"cb_{user_id}_{data}"
    cb.from_user = SimpleNamespace(id=user_id)
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock()
    msg = MagicMock(spec=types.Message)
    msg.message_id = 1234
    msg.chat = MagicMock(type="private", id=user_id)
    msg.photo = [MagicMock()] if is_photo else None
    msg.caption = "cap" if is_photo else None
    msg.reply_markup = reply_markup
    msg.edit_caption = AsyncMock()
    msg.edit_text = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    msg.answer = AsyncMock()
    msg.delete = AsyncMock()
    cb.message = msg
    return cb


def _extract_callbacks(kb) -> list[str]:
    out = []
    for row in kb.inline_keyboard:
        for btn in row:
            if btn.callback_data:
                out.append(btn.callback_data)
    return out


# ---------------------------------------------------------------------------
# 1. Daily Quests & Work Journey Cohesion
# ---------------------------------------------------------------------------

def test_daily_quests_uses_quest_pool_and_recovers_corrupt_state():
    ts = 1788700000
    items = {"daily_quests": {"date": dqe._get_current_date_str(ts), "quests": "broken"}}
    dq = dqe.get_or_create_daily_quests(items, now=ts)
    assert isinstance(dq["quests"], list)
    assert [q["id"] for q in dq["quests"]] == [q["id"] for q in dqe.QUEST_POOL]
    assert [q["title"] for q in dq["quests"]] == [q["title"] for q in dqe.QUEST_POOL]
    assert [q["target"] for q in dq["quests"]] == [q["target"] for q in dqe.QUEST_POOL]

    text, can_claim = dqe.render_quests_text(items, now=ts)
    assert not can_claim
    assert "/market" in text and "/auction" in text and "/bet" in text and "/court" in text
    kb_cbs = _extract_callbacks(dqe.build_quests_keyboard(items, now=ts))
    assert {"work_bottles", "work_dumpster", "work_flyers", "market_main_hub", "auc_page:1", "bet:hub", "court:info", "bank_main_hub", "work_refresh"}.issubset(set(kb_cbs))


@pytest.mark.asyncio
async def test_flyers_completes_risk_action_and_merges_sibling_board_quests(isolated_test_db):
    db = isolated_test_db
    shared_state._GLOBAL_WORK_COOLDOWNS.clear()
    uid = 925001
    now = 1788700000
    today = dqe._get_current_date_str(now)

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('b', 'b', 'b')")
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('vg', 'vg', 'vg')")
    # Board 'vg' already completed work_shifts (2/2); board 'b' is stale (0/2).
    b_items = {}
    vg_items = {}
    dqe.get_or_create_daily_quests(b_items, now=now)
    dqe.get_or_create_daily_quests(vg_items, now=now)
    dqe.record_quest_progress(vg_items, "work", count=2, now=now)

    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, ?)", (uid, json.dumps(b_items)))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'vg', 0, ?)", (uid, json.dumps(vg_items)))
    await db.commit()

    cb = _make_cb(uid, "work_flyers", is_photo=True)
    with patch("time.time", return_value=now), \
         patch("random.random", return_value=0.50), \
         patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(bot_helpers, "check_menu_owner", return_value=True), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=False)), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)):
        await economy_extension.cb_work_action(cb, board_id="b", original_user_id=uid)

    async with db.execute("SELECT active_items FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        saved_b = json.loads((await cur.fetchone())[0])

    assert saved_b["daily_quests"]["date"] == today
    assert dqe.are_all_quests_completed(saved_b, now=now) is True
    prog = {q["id"]: q["progress"] for q in saved_b["daily_quests"]["quests"]}
    assert prog == {"work_shifts": 2, "side_hustle": 1, "risk_action": 1}


@pytest.mark.asyncio
async def test_cb_work_quests_owner_guard_quiet_refresh_and_post_claim_lootbox_cta(isolated_test_db):
    db = isolated_test_db
    uid = 925002
    now = int(time.time())
    items = {}
    dqe.get_or_create_daily_quests(items, now=now)
    dqe.record_quest_progress(items, "work", count=2, now=now)
    dqe.record_quest_progress(items, "risk_action", count=1, now=now)
    await db.execute("INSERT INTO Users (user_id, board_id, balance, active_items) VALUES (?, 'b', 0, ?)", (uid, json.dumps(items)))
    await db.commit()

    # Non-owner blocked
    cb_stranger = _make_cb(uid + 99, "work_quests", is_photo=True)
    with patch.object(bot_helpers, "check_menu_owner", return_value=False):
        await economy_extension.cb_work_quests(cb_stranger, board_id="b", original_user_id=uid)
    assert "чужое меню" in cb_stranger.answer.call_args.args[0]
    cb_stranger.message.edit_caption.assert_not_awaited()

    # Owner gets claim button + hub links, and "message is not modified" stays quiet
    cb_owner = _make_cb(uid, "work_quests", is_photo=True)
    cb_owner.message.edit_caption = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified"))
    with patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(bot_helpers, "check_menu_owner", return_value=True):
        await economy_extension.cb_work_quests(cb_owner, board_id="b", original_user_id=uid)
    rendered_kb = cb_owner.message.edit_caption.call_args.kwargs["reply_markup"]
    assert "work_claim_quests" in _extract_callbacks(rendered_kb)
    assert "market_main_hub" in _extract_callbacks(rendered_kb)
    assert "auc_page:1" in _extract_callbacks(rendered_kb)
    cb_owner.answer.assert_awaited_once()

    # Claim transitions CTA to shop_cat_lootbox
    cb_claim = _make_cb(uid, "work_claim_quests", is_photo=True)
    with patch.object(economy_extension, "get_pool", AsyncMock(return_value=db)), \
         patch.object(bot_helpers, "check_menu_owner", return_value=True), \
         patch.object(bot_helpers, "check_user_is_muted", AsyncMock(return_value=False)), \
         patch.object(db_mod, "is_shadow_muted", AsyncMock(return_value=False)):
        await economy_extension.cb_work_claim_quests(cb_claim, board_id="b", original_user_id=uid)
    post_claim_kb = cb_claim.message.edit_caption.call_args.kwargs["reply_markup"]
    post_cbs = _extract_callbacks(post_claim_kb)
    assert "shop_cat_lootbox" in post_cbs
    assert "work_claim_quests" not in post_cbs


def test_work_engine_energy_hint_and_crosslinks():
    ok, amt, msg, drop = work_engine.execute_job_action("bottles", {"energy": 0, "work_shifts": 10})
    assert ok is False and amt == 0 and drop is None
    assert "/work overtime" not in msg
    assert "Въебать энергетик" in msg

    dossier = work_engine.format_vacancy_dossier("bottles", user_shifts=0, current_items={})
    assert "/market" in dossier and "/auction" in dossier and "/bank" in dossier

    rows_no_box = work_engine.get_work_crosslink_rows(has_lootbox=False)
    rows_box = work_engine.get_work_crosslink_rows(has_lootbox=True)
    cbs_no = {cb for row in rows_no_box for _lbl, cb in row}
    cbs_yes = {cb for row in rows_box for _lbl, cb in row}
    assert "shop_main_hub" in cbs_no
    assert "shop_cat_lootbox" in cbs_yes
    assert {"market_main_hub", "auc_page:1", "bet:hub", "court:info", "bank_main_hub"}.issubset(cbs_no)


# ---------------------------------------------------------------------------
# 2. Stats Hub Router Live Activity & Callback Safety
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stats_hub_live_activity_counts_and_zero_id_leak(isolated_test_db):
    db = isolated_test_db
    iso_uid = 925101
    iso_tag = get_anon_id(iso_uid)
    await db.execute("INSERT INTO Users (user_id, board_id, balance, is_isolated, active_items) VALUES (?, 'b', 50000, 1, '{}')", (iso_uid,))
    await db.execute(
        "INSERT INTO MarketListings (seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at) "
        "VALUES (?, 'b', 'knife_gun', 'weapon', 'Knife', '{}', 500.0, 'active', ?)",
        (iso_uid, time.time()),
    )
    auc_id = await whale_economy_engine.create_auction(db, "lootbox_bundle", "Bundle", "Desc", 4000.0, 500.0, 3600.0, "b")
    await db.execute(
        "UPDATE Auctions SET current_winner_id = ?, current_winner_name = ?, current_bid = 4000.0 WHERE id = ?",
        (iso_uid, f"Анон [{iso_tag}]", auc_id),
    )
    await db.commit()

    fake_bet = SimpleNamespace(resolved=False, board_id="b")
    fake_trial = SimpleNamespace(resolved=False, board_id="b", expires_at=time.time() + 300)
    fake_battle = SimpleNamespace(resolved=False, status="active", board_id="b")

    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)), \
         patch.dict(bet_engine._active_markets, {"m1": fake_bet}, clear=True), \
         patch.dict(court_engine._active_trials, {"t1": fake_trial}, clear=True), \
         patch.dict(battle_engine._active_battles, {"b1": fake_battle}, clear=True):
        live_sec = await stats_hub_router._build_live_activity_section(board_id="b")

    assert "1 лот." in live_sec
    assert "4,500 ₪" in live_sec
    assert "Барахолка: <b>1</b>" in live_sec
    assert "Ставки: <b>1</b>" in live_sec
    assert "Суд: <b>1</b>" in live_sec
    assert "Баттл: <b>1</b>" in live_sec
    assert str(iso_uid) not in live_sec
    assert iso_tag not in live_sec


@pytest.mark.asyncio
async def test_stats_hub_handles_missing_user_and_not_modified_and_surfaces_hubs():
    kb_cbs = set(_extract_callbacks(stats_hub_router.build_stats_hub_keyboard()))
    assert {
        "auc_page:1", "market_main_hub", "bet:hub", "court:info",
        "battle:hub", "darknet_hub", "work_main_hub", "bank_main_hub",
        "shub:economy", "shub:pvp", "shub:drama", "shub:memes", "shub:wrapped", "shub:refresh",
    }.issubset(kb_cbs)

    poster_cbs = set(_extract_callbacks(stats_hub_router.build_poster_nav_keyboard("economy")))
    assert {"auc_page:1", "market_main_hub", "shub:home", "shub:wrapped"}.issubset(poster_cbs)

    # Missing from_user must not AttributeError
    cb_nouser = _make_cb(1, "shub:economy")
    cb_nouser.from_user = None
    await stats_hub_router.on_stats_v2_callback(cb_nouser, board_id="b")
    cb_nouser.answer.assert_awaited_once()

    # Refresh with message is not modified stays quiet
    cb_refresh = _make_cb(925102, "shub:refresh", is_photo=False)
    cb_refresh.message.edit_text = AsyncMock(
        side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: message is not modified")
    )
    with patch("stats_v2.generate_instant_snapshot_text", return_value=("SNAPSHOT", {})), \
         patch.object(stats_hub_router, "_build_live_activity_section", AsyncMock(return_value="\nLIVE")):
        await stats_hub_router.on_stats_v2_callback(cb_refresh, board_id="b")
    cb_refresh.answer.assert_awaited_once()


# ---------------------------------------------------------------------------
# 3. Auction Engine UX, Outbid Quick-Bid, Listing Refresh & Raid Isolation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_outbid_notification_includes_quick_bid_button_and_listing_refreshes(isolated_test_db):
    db = isolated_test_db
    prev_uid = 925201
    bidder_uid = 925202
    await db.execute("INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', 50000, 'active', 0, '{}')", (prev_uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', 50000, 'active', 0, '{}')", (bidder_uid,))
    auc_id = await whale_economy_engine.create_auction(db, "cyberchad_hit", "Hit Lot", "Desc", 2000.0, 500.0, 3600.0, "b")
    await whale_economy_engine.place_auction_bid(db, auc_id, prev_uid, "Prev", 2000.0, "b")
    auction_engine.user_bid_last_action.clear()

    listing_kb = auction_engine.build_auction_list_kb(1, 1, page_auctions=[{
        "id": auc_id, "start_price": 2000.0, "current_bid": 2000.0, "min_bid_step": 500.0, "current_winner_id": prev_uid,
    }])
    cb = _make_cb(bidder_uid, f"auc:quick_bid:{auc_id}:2500", is_photo=False, reply_markup=listing_kb)
    with patch("auction_engine.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        await auction_engine.cb_auction_quick_bid(cb, board_id="b")

    # Outbid DM carries 1-tap raise button for next_min=3000
    assert cb.bot.send_message.await_count == 1
    dm_kwargs = cb.bot.send_message.call_args.kwargs
    assert dm_kwargs["chat_id"] == prev_uid
    dm_cbs = _extract_callbacks(dm_kwargs["reply_markup"])
    assert f"auc:quick_bid:{auc_id}:3000" in dm_cbs

    # Listing message text itself refreshed with new bid (2 500 ₪), not left stale
    cb.message.edit_text.assert_awaited_once()
    refreshed_text = cb.message.edit_text.call_args.kwargs["text"]
    assert "2 500 ₪" in refreshed_text
    assert "3000" in refreshed_text


@pytest.mark.asyncio
async def test_empty_auction_guidance_and_raid_target_isolation_masking(isolated_test_db):
    db = isolated_test_db
    # Empty /auction shows flash cadence & alternatives
    msg = MagicMock()
    msg.board_id = "b"
    msg.from_user = SimpleNamespace(id=925300)
    msg.text = "/auction"
    msg.reply = AsyncMock()
    with patch("auction_engine.get_pool", AsyncMock(return_value=db)), \
         patch("common.config.ADMIN_IDS", {999999}):
        await auction_engine.cmd_auction(msg)
    empty_txt = msg.reply.call_args.args[0]
    assert "/whale_safe" in empty_txt and "/raid_oligarch" in empty_txt and "/market" in empty_txt
    empty_cbs = set(_extract_callbacks(msg.reply.call_args.kwargs["reply_markup"]))
    assert {"market_main_hub", "bank_main_hub", "work_main_hub", "menu_main"}.issubset(empty_cbs)

    # Empty cb_auction_page gives actionable alert
    cb_empty = _make_cb(925300, "auc_page:1")
    with patch("auction_engine.get_pool", AsyncMock(return_value=db)):
        await auction_engine.cb_auction_page(cb_empty)
    alert_txt = cb_empty.answer.call_args.args[0]
    assert "/market" in alert_txt and "/whale_safe" in alert_txt

    # cmd_raid_oligarch masks isolated target tag in lobby message & push
    caller_uid = 925301
    iso_target = 925302
    iso_tag = get_anon_id(iso_target)
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'b', 5000, 30, 0, '{}')", (caller_uid,))
    await db.execute("INSERT INTO Users (user_id, board_id, balance, posts_count, is_isolated, active_items) VALUES (?, 'b', 500000, 50, 1, '{}')", (iso_target,))
    await db.commit()

    raid_msg = MagicMock()
    raid_msg.board_id = "b"
    raid_msg.from_user = SimpleNamespace(id=caller_uid)
    raid_msg.chat = SimpleNamespace(id=caller_uid)
    raid_msg.text = "/raid_oligarch"
    raid_msg.reply_to_message = SimpleNamespace(message_id=55, from_user=SimpleNamespace(id=iso_target, is_bot=False))
    raid_msg.reply = AsyncMock()
    raid_msg.bot = MagicMock()

    def _close_coro(coro, **_kw):
        if hasattr(coro, "close"):
            coro.close()
        return MagicMock()

    auction_engine._ACTIVE_RAIDS.clear()
    with patch("auction_engine.get_pool", AsyncMock(return_value=db)), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)), \
         patch("auction_engine.spawn_task", side_effect=_close_coro):
        await auction_engine.cmd_raid_oligarch(raid_msg, board_id="b")
    raid_text = raid_msg.reply.call_args.args[0]
    assert iso_tag not in raid_text
    assert "Олигарх: <b>Анон</b>" in raid_text
    auction_engine._ACTIVE_RAIDS.clear()


def test_format_outbid_notification_handles_nan_bid():
    txt = auction_engine.format_outbid_notification(1, "Lot", 1000, float("nan"), "123456789", float("inf"))
    assert "123456789" not in txt
    assert "<code>/bid 1 1000</code>" in txt


def test_all_crosslink_callbacks_have_registered_handlers():
    """Ensures none of our hub/quest/auction inline buttons point at dead callback strings."""
    target_cbs = (
        set(_extract_callbacks(stats_hub_router.build_stats_hub_keyboard()))
        | set(_extract_callbacks(stats_hub_router.build_poster_nav_keyboard("economy")))
        | set(_extract_callbacks(dqe.build_quests_keyboard({})))
        | set(_extract_callbacks(auction_engine.build_auction_list_kb(1, 1)))
        | {cb for row in work_engine.get_work_crosslink_rows(False) for _t, cb in row}
        | {cb for row in work_engine.get_work_crosslink_rows(True) for _t, cb in row}
    )
    # Check exact handler registration across routers / main.py
    sources = {}
    for fname in (
        "main.py", "economy_extension.py", "auction_engine.py", "bank_engine.py",
        "market_engine.py", "bet_engine.py", "court_engine.py", "battle_engine.py",
        "criminal_syndicate_engine.py", "stats_hub_router.py",
    ):
        with open(fname, "r", encoding="utf-8") as f:
            sources[fname] = f.read()
    combined = "\n".join(sources.values())

    exact_checks = {
        "market_main_hub": r'"market_main_hub"',
        "bank_main_hub": r'"bank_main_hub"',
        "shop_main_hub": r'"shop_main_hub"',
        "shop_cat_lootbox": r'"shop_cat_lootbox"',
        "work_main_hub": r'"work_main_hub"',
        "work_refresh": r'"work_refresh"',
        "work_bottles": r'"work_bottles"',
        "work_dumpster": r'"work_dumpster"',
        "work_flyers": r'"work_flyers"',
        "auc_page:1": r'"auc_page:"',
        "bet:hub": r'"bet:hub"',
        "court:info": r'"court:info"',
        "battle:hub": r'"battle:hub"',
        "darknet_hub": r'"darknet_hub"',
        "menu_main": r'startswith\("menu_"\)',
        "shub:economy": r'startswith\("shub:"\)',
    }
    for cb in sorted(target_cbs):
        if cb.startswith("shub:"):
            pat = exact_checks["shub:economy"]
        elif cb.startswith("auc_page:"):
            pat = exact_checks["auc_page:1"]
        else:
            pat = exact_checks.get(cb, re.escape(f'"{cb}"'))
        assert re.search(pat, combined), f"Callback {cb!r} has no matching handler pattern {pat!r}"
