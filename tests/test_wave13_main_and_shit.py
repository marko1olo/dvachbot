# -*- coding: utf-8 -*-
"""
Wave 13 targeted regression tests for main.py and handlers/message_router.py.
Covers:
1. /shit charge stacking (up to 20), shop buy, lightweight 3s / 6-per-30s cooldown,
   shit_stacks duration stacking capped at 3h, victim DM throttle (1/60s),
   and 3rd button fast_rescue:extinguish.
2. /extinguish (self & rescue) and cb_fast_rescue("extinguish") washing all shit_stacks
   with exact count report; disarming shit_gun also clears shit_charges.
3. /drop and cb_drop_handler restoring Анон [tag] and masking ONLY when is_isolated=1.
4. cmd_ban and cmd_toggle_gif resolving by anon tag, displaying dual identity
   (Анон [tag] + TG ID), and reporting exact colliding candidate IDs.
5. /daily cross-board sync preventing double-claim on 2nd board + UserTransactions entry.
6. SITE_ONLINE=False hiding menu_token from get_quick_menu_keyboard and replacing
   dead tgach.top buttons/links in get_help_keyboard & format_boards_menu_text.
7. _process_loli_reward_and_risk blocking payouts under active shadow mute.
8. handlers/message_router.py contextual nudges: hostile reactions -> /court and
   hot alternating argument -> /battle (thresholds, cooldowns, isolation/shadow skips).
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import common.config as common_config
import drop_engine
import handlers.message_router as mr
import main
from common.anon_identity import clear_admin_tag_cache, get_anon_id


class _DummyLock:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _find_colliding_pair() -> tuple[int, int, str]:
    seen: dict[str, int] = {}
    for uid in range(1, 50_000):
        tag = get_anon_id(uid, "ru").lower()
        if tag in seen:
            return seen[tag], uid, get_anon_id(uid, "ru")
        seen[tag] = uid
    raise AssertionError("Expected collision in get_anon_id within 50k IDs")


def _make_msg(user_id: int, text: str = "", *, with_reply: bool = False, chat_id: int | None = None) -> MagicMock:
    m = MagicMock()
    m.from_user = SimpleNamespace(id=user_id, is_bot=False, username="tester", first_name="Test")
    m.chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id)
    m.message_id = 1001
    m.text = text
    m.caption = None
    m.answer = AsyncMock()
    m.reply = AsyncMock()
    m.delete = AsyncMock()
    m.bot = MagicMock()
    m.bot.id = 999999
    m.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=555))
    if with_reply:
        m.reply_to_message = MagicMock()
        m.reply_to_message.chat = SimpleNamespace(id=777001)
        m.reply_to_message.message_id = 4242
        m.reply_to_message.from_user = SimpleNamespace(id=999999, is_bot=True)
    else:
        m.reply_to_message = None
    return m


def _make_cb(user_id: int, data: str, *, caption: str | None = None) -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, is_bot=False, username="tester", first_name="Test")
    cb.data = data
    cb.answer = AsyncMock()
    cb.bot = MagicMock()
    cb.bot.send_message = AsyncMock()
    cb.message = AsyncMock()
    cb.message.chat = SimpleNamespace(id=user_id)
    cb.message.message_id = 777
    cb.message.caption = caption
    cb.message.text = None if caption is not None else "old text"
    cb.message.edit_caption = AsyncMock()
    cb.message.edit_text = AsyncMock()
    cb.message.edit_reply_markup = AsyncMock()
    return cb


async def _seed_user(
    db,
    uid: int,
    board_id: str = "b",
    balance: float = 1000.0,
    posts_count: int = 50,
    active_items: dict | None = None,
    is_isolated: int = 0,
):
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)", (board_id, f"/{board_id}/"))
    await db.execute(
        "INSERT OR REPLACE INTO Users (user_id, board_id, balance, posts_count, active_items, is_isolated, status) "
        "VALUES (?, ?, ?, ?, ?, ?, 'active')",
        (uid, board_id, balance, posts_count, json.dumps(active_items or {}), is_isolated),
    )
    await db.commit()


async def _get_items(db, uid: int, board_id: str = "b") -> dict:
    async with db.execute(
        "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
        (uid, board_id),
    ) as cur:
        row = await cur.fetchone()
    return json.loads(row[0]) if row and row[0] else {}


# ---------------------------------------------------------------------------
# 1. /shit rebalance: charge stacking, cooldown, shit_stacks cap, DM throttle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shit_stacks_charges_debuffs_cooldown_and_victim_dm_button(isolated_test_db):
    db = isolated_test_db
    attacker, victim = 50101, 50102
    main._SHIT_USER_COOLDOWN.clear()
    main._SHIT_DM_THROTTLE.clear()
    await _seed_user(db, attacker, "b", balance=5000.0, posts_count=40, active_items={"shit_gun": True, "shit_charges": 8})
    await _seed_user(
        db,
        victim,
        "b",
        balance=5000.0,
        posts_count=40,
        active_items={"extinguisher_obep": True, "extinguisher_obep_charges": 3},
    )

    msg = _make_msg(attacker, "/shit", with_reply=True)
    main.message_to_post[(777001, 4242)] = 9001
    main.messages_storage[9001] = {"author_id": victim, "board_id": "b", "content": {}}
    base_t = 1_800_000_000.0
    t_holder = [base_t]

    try:
        with (
            patch("main.get_pool", AsyncMock(return_value=db)),
            patch("main.db_lock", _DummyLock()),
            patch("main.log_global_event", AsyncMock()),
            patch("main.get_author_id_by_reply", AsyncMock(return_value=victim)),
            patch("main.get_post_num_by_reply", AsyncMock(return_value=9001)),
            patch("main.is_admin", return_value=False),
            patch("time.time", side_effect=lambda: t_holder[0]),
        ):
            # Hit 1: consumes 1 charge (8 -> 7), sets shit_stacks=1, sends DM with extinguish button
            await main.cmd_shit(msg, board_id="b")
            att_items = await _get_items(db, attacker)
            vic_items = await _get_items(db, victim)
            assert att_items["shit_charges"] == 7
            assert att_items["shit_gun"] is True
            assert vic_items["shit_stacks"] == 1
            first_until = vic_items["shit_until"]
            assert first_until > base_t
            assert msg.bot.send_message.await_count == 1
            dm_kwargs = msg.bot.send_message.call_args.kwargs
            btn_datas = [b.callback_data for row in dm_kwargs["reply_markup"].inline_keyboard for b in row]
            assert "fast_rescue:extinguish" in btn_datas
            dm_texts = " ".join(b.text for row in dm_kwargs["reply_markup"].inline_keyboard for b in row)
            assert "3 зар." in dm_texts

            # Too soon (+1.5s < 3s): blocked by lightweight _SHIT_USER_COOLDOWN, charge preserved
            t_holder[0] = base_t + 1.5
            await main.cmd_shit(msg, board_id="b")
            assert (await _get_items(db, attacker))["shit_charges"] == 7

            # Hit 2 (+4s): stacks onto already-shat target (no 1h block!), DM throttled (<60s)
            t_holder[0] = base_t + 4.0
            await main.cmd_shit(msg, board_id="b")
            att_items2 = await _get_items(db, attacker)
            vic_items2 = await _get_items(db, victim)
            assert att_items2["shit_charges"] == 6
            assert vic_items2["shit_stacks"] == 2
            assert vic_items2["shit_until"] >= first_until
            assert msg.bot.send_message.await_count == 1  # Throttled!

            # Hits 3..6 (+8, +12, +16, +20s): allowed (6 throws per 30s window)
            for step, expected_rem, expected_stacks in ((8.0, 5, 3), (12.0, 4, 4), (16.0, 3, 5), (20.0, 2, 6)):
                t_holder[0] = base_t + step
                await main.cmd_shit(msg, board_id="b")
                assert (await _get_items(db, attacker))["shit_charges"] == expected_rem
                assert (await _get_items(db, victim))["shit_stacks"] == expected_stacks

            # 7th throw within 30s window (+24s): blocked by 6-per-30s cap
            t_holder[0] = base_t + 24.0
            await main.cmd_shit(msg, board_id="b")
            assert (await _get_items(db, attacker))["shit_charges"] == 2
            assert (await _get_items(db, victim))["shit_stacks"] == 6

            # After +31s, first throw at t=0 expired from 30s window; verify 3h cap (10800s) is strictly enforced
            vic_items3 = await _get_items(db, victim)
            vic_items3["shit_until"] = int(base_t + 31.0 + main.SHIT_MAX_STACK_SECONDS - 100)
            await db.execute(
                "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
                (json.dumps(vic_items3), victim),
            )
            await db.commit()
            t_holder[0] = base_t + 31.0
            await main.cmd_shit(msg, board_id="b")
            vic_items4 = await _get_items(db, victim)
            assert vic_items4["shit_until"] <= int(base_t + 31.0 + main.SHIT_MAX_STACK_SECONDS)
            assert vic_items4["shit_stacks"] == 7
    finally:
        main.message_to_post.pop((777001, 4242), None)
        main.messages_storage.pop(9001, None)
        main._SHIT_USER_COOLDOWN.clear()
        main._SHIT_DM_THROTTLE.clear()


@pytest.mark.asyncio
async def test_shit_shop_buy_caps_at_20_charges():
    ai = {"shit_gun": True, "shit_charges": 19}
    assert main._get_shit_charges(ai) == 19
    rem = main._consume_shit_charge(ai)
    assert rem == 18 and ai["shit_charges"] == 18 and ai["shit_gun"] is True
    assert main.SHIT_MAX_CHARGES == 20
    # Legacy shit_gun=True without shit_charges counts as 1
    legacy = {"shit_gun": True}
    assert main._get_shit_charges(legacy) == 1
    assert main._consume_shit_charge(legacy) == 0
    assert legacy["shit_gun"] is False and legacy["shit_charges"] == 0


# ---------------------------------------------------------------------------
# 2. /extinguish & fast_rescue:extinguish wash all shit_stacks; disarm clears shit_charges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extinguish_self_and_fast_rescue_wash_all_shit_stacks(isolated_test_db):
    db = isolated_test_db
    uid = 50201
    now = int(time.time())
    await _seed_user(
        db,
        uid,
        "b",
        balance=1000.0,
        active_items={
            "extinguisher_obep": True,
            "extinguisher_obep_charges": 3,
            "shit_until": now + 5400,
            "shit_stacks": 4,
        },
    )

    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.db_lock", _DummyLock()),
        patch("main.storage_lock", _DummyLock()),
    ):
        msg = _make_msg(uid, "/extinguish")
        await main.cmd_extinguish(msg, board_id="b")
        reply_txt = msg.reply.call_args[0][0]
        assert "4" in reply_txt and "сло" in reply_txt.lower()
        items = await _get_items(db, uid)
        assert items["extinguisher_obep_charges"] == 2
        assert "shit_until" not in items
        assert "shit_stacks" not in items

        # Now re-apply stacks and wash via fast_rescue:extinguish button
        items["shit_until"] = now + 3600
        items["shit_stacks"] = 3
        await db.execute(
            "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = 'b'",
            (json.dumps(items), uid),
        )
        await db.commit()

        cb = _make_cb(uid, "fast_rescue:extinguish")
        await main.cb_fast_rescue(cb, board_id="b")
        cb.answer.assert_awaited()
        edit_txt = cb.message.edit_text.call_args[0][0]
        assert "3" in edit_txt and "сло" in edit_txt.lower()
        items_after = await _get_items(db, uid)
        assert items_after["extinguisher_obep_charges"] == 1
        assert "shit_until" not in items_after
        assert "shit_stacks" not in items_after


@pytest.mark.asyncio
async def test_extinguish_offensive_disarm_clears_shit_charges(isolated_test_db):
    db = isolated_test_db
    cop, target = 50210, 50211
    await _seed_user(db, cop, "b", posts_count=50, active_items={"extinguisher_obep": True, "extinguisher_obep_charges": 1})
    await _seed_user(db, target, "b", posts_count=50, active_items={"shit_gun": True, "shit_charges": 7})

    msg = _make_msg(cop, "/extinguish", with_reply=True)
    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.db_lock", _DummyLock()),
        patch("main.storage_lock", _DummyLock()),
        patch("main.get_author_id_by_reply", AsyncMock(return_value=target)),
        patch("main.is_admin", return_value=False),
        patch("main.log_global_event", AsyncMock()),
    ):
        await main.cmd_extinguish(msg, board_id="b")
    t_items = await _get_items(db, target)
    assert "shit_gun" not in t_items
    assert "shit_charges" not in t_items
    assert main._get_shit_charges(t_items) == 0


# ---------------------------------------------------------------------------
# 3. /drop & cb_drop_handler: restore Анон [tag], mask ONLY when is_isolated=1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_drop_shows_anon_tag_and_masks_isolated(isolated_test_db):
    db = isolated_test_db
    drop_engine.reset_drop_cooldowns()
    drop_engine.active_drops.clear()
    drop_engine._drop_messages.clear()

    donor_norm, donor_iso, claimer_norm, late_uid = 50301, 50302, 50303, 50304
    await _seed_user(db, donor_norm, "b", balance=5000.0, is_isolated=0)
    await _seed_user(db, donor_iso, "b", balance=5000.0, is_isolated=1)
    await _seed_user(db, claimer_norm, "b", balance=1000.0, is_isolated=0)
    await _seed_user(db, late_uid, "b", balance=1000.0, is_isolated=0)

    normal_label = await main._format_public_anon_label(db, donor_norm, "b", "ru")
    iso_label = await main._format_public_anon_label(db, donor_iso, "b", "ru")
    assert normal_label == f"Анон [{get_anon_id(donor_norm, 'ru')}]"
    assert iso_label == "Анон"

    ok, _, drop_rec = await drop_engine.create_money_drop(
        donor_id=donor_norm,
        donor_name=normal_label,
        board_id="b",
        amount=500,
        db_lock=_DummyLock(),
        db_conn=db,
        check_cooldown=False,
    )
    assert ok
    ok_c, _, _ = await drop_engine.claim_money_drop(
        drop_id=drop_rec.drop_id,
        claimer_id=claimer_norm,
        claimer_name=f"Анон [{get_anon_id(claimer_norm, 'ru')}]",
        claimer_board_id="b",
        db_lock=_DummyLock(),
        db_conn=db,
        check_reaction_delay=False,
        check_claimer_rate_limit=False,
        check_farm_laundering=False,
        check_anti_snipe=False,
    )
    assert ok_c

    cb = _make_cb(late_uid, f"drop:claim:{drop_rec.drop_id}", caption="old")
    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.db_lock", _DummyLock()),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
    ):
        await main.cb_drop_handler(cb, board_id="b")

    cap = cb.message.edit_caption.call_args.kwargs["caption"]
    assert f"Анон [{get_anon_id(donor_norm, 'ru')}]" in cap
    assert f"Анон [{get_anon_id(claimer_norm, 'ru')}]" in cap
    drop_engine.reset_drop_cooldowns()


# ---------------------------------------------------------------------------
# 4. Admin dual identity + tag resolution + collision handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_ban_and_toggle_gif_resolve_tag_and_collision(isolated_test_db):
    db = isolated_test_db
    clear_admin_tag_cache()
    admin_id = 1
    target_uid = 50401
    c1, c2, c_tag = _find_colliding_pair()
    await _seed_user(db, target_uid, "b")
    await _seed_user(db, c1, "b")
    await _seed_user(db, c2, "b")

    tag = get_anon_id(target_uid, "ru")
    main.board_data.setdefault("b", {"users": {"active": set(), "banned": set()}, "user_settings": {}, "mutes": {}, "shadow_mutes": {}})

    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.is_admin", side_effect=lambda uid, bid=None: uid == admin_id),
        patch("main.get_post_by_num", AsyncMock(return_value=None)),
        patch("main.update_user_settings_db", AsyncMock(return_value=True)),
        patch("main.log_global_event", AsyncMock()) as mock_log,
    ):
        # cmd_ban by [tag] shows dual identity (tag + TG ID)
        msg_ban = _make_msg(admin_id, f"/ban [{tag}]")
        await main.cmd_ban(msg_ban, board_id="b", stream="ru")
        ban_txt = msg_ban.answer.call_args[0][0]
        assert tag in ban_txt and str(target_uid) in ban_txt

        # cmd_ban collision reports both candidate IDs without picking randomly
        msg_col = _make_msg(admin_id, f"/ban {c_tag}")
        await main.cmd_ban(msg_col, board_id="b", stream="ru")
        col_txt = msg_col.answer.call_args[0][0]
        assert str(c1) in col_txt and str(c2) in col_txt

        # cmd_toggle_gif by [tag] shows dual identity in response and global log
        msg_gif = _make_msg(admin_id, f"/togglegif [{tag}]")
        await main.cmd_toggle_gif(msg_gif, board_id="b", stream="ru")
        gif_txt = msg_gif.answer.call_args[0][0]
        assert tag in gif_txt and str(target_uid) in gif_txt
        assert tag in mock_log.call_args[0][1] and str(target_uid) in mock_log.call_args[0][1]


# ---------------------------------------------------------------------------
# 5. /daily cross-board sync + transaction log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_daily_cross_board_sync_blocks_double_claim_and_logs_tx(isolated_test_db):
    db = isolated_test_db
    uid = 50501
    await _seed_user(db, uid, "b", balance=100.0, active_items={})
    await _seed_user(db, uid, "a", balance=100.0, active_items={})

    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.db_lock", _DummyLock()),
        patch("banner_manager.send_banner_message", AsyncMock()) as mock_banner,
    ):
        msg_b = _make_msg(uid, "/daily")
        await main.cmd_daily(msg_b, board_id="b", stream="ru")
        assert mock_banner.await_count == 1

        # Second claim on /a/ must be blocked by cross-board sync
        msg_a = _make_msg(uid, "/daily")
        await main.cmd_daily(msg_a, board_id="a", stream="ru")
        assert mock_banner.await_count == 1
        assert "уже получен" in msg_a.answer.call_args[0][0]

    async with db.execute(
        "SELECT category, amount FROM UserTransactions WHERE user_id = ? AND category = 'daily'",
        (uid,),
    ) as cur:
        rows = await cur.fetchall()
    assert len(rows) == 1
    assert rows[0][1] > 0


# ---------------------------------------------------------------------------
# 6. SITE_ONLINE=False hides dead tgach.top UI & links
# ---------------------------------------------------------------------------


def test_site_offline_hides_token_button_and_dead_links(monkeypatch):
    monkeypatch.setattr(common_config, "SITE_ONLINE", False, raising=False)
    assert main._is_site_online() is False

    qm = main.get_quick_menu_keyboard("b", "ru")
    qm_cbs = [b.callback_data for row in qm.inline_keyboard for b in row if b.callback_data]
    assert "menu_token" not in qm_cbs

    kb_boards = main.get_help_keyboard("boards", "b", "ru", quiet_count=2)
    kb_urls = [b.url for row in kb_boards.inline_keyboard for b in row if b.url]
    assert all("tgach.top" not in u for u in kb_urls)

    kb_quiet = main.get_help_keyboard("boards_quiet", "b", "ru", quiet_count=2)
    q_urls = [b.url for row in kb_quiet.inline_keyboard for b in row if b.url]
    q_cbs = [b.callback_data for row in kb_quiet.inline_keyboard for b in row if b.callback_data]
    assert all("tgach.top" not in u for u in q_urls)
    assert "menu_threads" in q_cbs

    txt_active = main.format_boards_menu_text(main.BOARD_CONFIG, None, lang="ru", show_quiet=False)
    txt_quiet = main.format_boards_menu_text(main.BOARD_CONFIG, None, lang="ru", show_quiet=True)
    assert "tgach.top" not in txt_active
    assert "https://tgach.top" not in txt_quiet


# ---------------------------------------------------------------------------
# 7. /loli payout blocked under active shadow mute
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loli_reward_blocked_when_shadow_muted(isolated_test_db):
    db = isolated_test_db
    uid = 50701
    main.USER_LOLI_REWARD_COOLDOWN.pop(uid, None)
    await _seed_user(db, uid, "b", balance=100.0)

    msg = _make_msg(uid, "/loli")
    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=True)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
    ):
        await main._process_loli_reward_and_risk(msg, "b", uid, pic_count=2)

    async with db.execute("SELECT balance FROM Users WHERE user_id = ? AND board_id = 'b'", (uid,)) as cur:
        bal = (await cur.fetchone())[0]
    assert bal == 100.0
    assert uid not in main.USER_LOLI_REWARD_COOLDOWN


@pytest.mark.asyncio
async def test_shit_spam_10_times_and_fast_rescue_extinguish_ownership(isolated_test_db):
    """Simulate spammer with 20 shit_charges throwing 10x + victim washing all layers with 1 click."""
    db = isolated_test_db
    attacker, victim = 50801, 50802
    main._SHIT_USER_COOLDOWN.clear()
    main._SHIT_DM_THROTTLE.clear()
    await _seed_user(db, attacker, "b", posts_count=50, active_items={"shit_gun": True, "shit_charges": 20})
    await _seed_user(
        db,
        victim,
        "b",
        posts_count=50,
        active_items={"extinguisher_obep": True, "extinguisher_obep_charges": 2},
    )

    msg = _make_msg(attacker, "/shit", with_reply=True)
    main.message_to_post[(777001, 4242)] = 9801
    main.messages_storage[9801] = {"author_id": victim, "board_id": "b", "content": {}}
    base_t = 1_800_100_000.0
    t_holder = [base_t]
    try:
        with (
            patch("main.get_pool", AsyncMock(return_value=db)),
            patch("main.db_lock", _DummyLock()),
            patch("main.log_global_event", AsyncMock()),
            patch("main.get_author_id_by_reply", AsyncMock(return_value=victim)),
            patch("main.get_post_num_by_reply", AsyncMock(return_value=9801)),
            patch("main.is_admin", return_value=False),
            patch("time.time", side_effect=lambda: t_holder[0]),
        ):
            # 10 throws spaced by 2s under 3s / 6-per-30s cooldown:
            # 0 (hit), 2 (CD), 4 (hit), 6 (CD), 8 (hit), 10 (CD), 12 (hit), 14 (CD), 16 (hit), 18 (CD)
            # -> 5 hits land, max 1 DM/60s!
            for i in range(10):
                t_holder[0] = base_t + i * 2.0
                await main.cmd_shit(msg, board_id="b")
            att = await _get_items(db, attacker)
            vic = await _get_items(db, victim)
            assert att["shit_charges"] == 15  # 5 landed, 5 blocked by cooldown
            assert vic["shit_stacks"] == 5
            assert vic["shit_until"] <= int(base_t + 16.0 + main.SHIT_MAX_STACK_SECONDS)
            assert msg.bot.send_message.await_count == 1  # Strictly <= 1 DM / 60s

            # Third party (attacker) clicking fast_rescue:extinguish cannot drain victim's extinguisher
            cb_other = _make_cb(attacker, "fast_rescue:extinguish")
            await main.cb_fast_rescue(cb_other, board_id="b")
            assert (await _get_items(db, victim))["extinguisher_obep_charges"] == 2
            assert (await _get_items(db, victim))["shit_stacks"] == 5

            # Victim clicks fast_rescue:extinguish once -> washes ALL 5 layers and spends 1 charge
            cb_vic = _make_cb(victim, "fast_rescue:extinguish")
            await main.cb_fast_rescue(cb_vic, board_id="b")
            vic_after = await _get_items(db, victim)
            assert vic_after["extinguisher_obep_charges"] == 1
            assert "shit_until" not in vic_after and "shit_stacks" not in vic_after
            assert "5" in cb_vic.message.edit_text.call_args[0][0]
    finally:
        main.message_to_post.pop((777001, 4242), None)
        main.messages_storage.pop(9801, None)
        main._SHIT_USER_COOLDOWN.clear()
        main._SHIT_DM_THROTTLE.clear()


@pytest.mark.asyncio
async def test_admin_unban_and_whois_collision_and_board_chunk_cleanup(isolated_test_db):
    db = isolated_test_db
    clear_admin_tag_cache()
    admin_id = 1
    c1, c2, c_tag = _find_colliding_pair()
    await _seed_user(db, c1, "b")
    await _seed_user(db, c2, "b")
    main.board_data.setdefault("b", {"users": {"active": set(), "banned": set()}, "user_settings": {}, "mutes": {}, "shadow_mutes": {}})

    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.is_admin", side_effect=lambda uid, bid=None: uid == admin_id),
        patch("main.get_post_by_num", AsyncMock(return_value=None)),
    ):
        for cmd_fn, cmd_txt in ((main.cmd_ban, f"/ban {c_tag}"), (main.cmd_unban, f"/unban {c_tag}"), (main.cmd_whois, f"/whois {c_tag}")):
            m = _make_msg(admin_id, cmd_txt)
            await cmd_fn(m, board_id="b", stream="ru")
            out = m.answer.call_args[0][0]
            assert str(c1) in out and str(c2) in out, f"{cmd_fn.__name__} failed collision report: {out!r}"

    # Verify _build_board_chunk_with_meta strips zero-width chars, Пост № headers, and bot-promo lines
    now = time.time()
    posts = [
        (1001, {"board_id": "b", "author_id": 111, "timestamp": now - 30, "content": {"type": "text", "text": "\u2060\u200bПост №1001\nНормальное сообщение анона про линукс"}}),
        (1002, {"board_id": "b", "author_id": 112, "timestamp": now - 20, "content": {"type": "text", "text": "✅ Подборка обновилась — заходи в закрытый каталог!"}}),
        (1003, {"board_id": "b", "author_id": 113, "timestamp": now - 10, "content": {"type": "text", "text": "🔥 ГОРЯЧИЕ ТРЕДЫ ЗА 8 ЧАСОВ\n1. Тред"}}),
    ]
    main.messages_storage[1001], main.messages_storage[1002], main.messages_storage[1003] = posts[0][1], posts[1][1], posts[2][1]
    try:
        chunk, _ = await main._build_board_chunk_with_meta("b", hours=6, lang="ru")
        assert "\u2060" not in chunk and "\u200b" not in chunk
        assert "Пост №1001" not in chunk
        assert "Подборка обновилась" not in chunk
        assert "ГОРЯЧИЕ ТРЕДЫ ЗА 8 ЧАСОВ" not in chunk
        assert "Нормальное сообщение анона про линукс" in chunk
    finally:
        for pn in (1001, 1002, 1003):
            main.messages_storage.pop(pn, None)

    prompt, _info, _ch, _blat, _wh = await main._get_summarize_prompt_and_chunk("b", None, {}, "ru", 3)
    assert f"Сегодня {time.gmtime().tm_year} год" in prompt


# ---------------------------------------------------------------------------
# 8. message_router contextual nudges (/court on hostile reactions, /battle on hot argument)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hostile_reaction_court_nudge_thresholds_and_cooldowns(isolated_test_db):
    db = isolated_test_db
    author, r1, r2, r3, iso_u = 60101, 60102, 60103, 60104, 60105
    await _seed_user(db, iso_u, "b", is_isolated=1)
    mr._HOSTILE_POST_REACTIONS.clear()
    mr._HOSTILE_COURT_NOTIFIED_POSTS.clear()
    mr._HOSTILE_COURT_USER_CD.clear()

    bot = MagicMock()
    bot.send_message = AsyncMock()
    t0 = 1_800_000_000.0

    with (
        patch.object(mr, "get_pool", AsyncMock(return_value=db)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
    ):
        # 1st hostile reaction: below threshold (need >=2 unique)
        assert not await mr._maybe_send_hostile_court_nudge(bot, 7001, author, r1, {"💩"}, "b", now_ts=t0)
        # Isolated 2nd reactor: skipped
        assert not await mr._maybe_send_hostile_court_nudge(bot, 7001, author, iso_u, {"🤮"}, "b", now_ts=t0 + 5)
        # Eligible 2nd unique reactor: fires once with court:quick:7001
        assert await mr._maybe_send_hostile_court_nudge(bot, 7001, author, r2, {"🤡"}, "b", now_ts=t0 + 10)
        assert bot.send_message.await_count == 1
        cb_data = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        assert cb_data == "court:quick:7001"
        # Same post ever again: suppressed
        assert not await mr._maybe_send_hostile_court_nudge(bot, 7001, author, r3, {"👎"}, "b", now_ts=t0 + 15)
        # Different post, same reactor r2 within 4h user cooldown: suppressed
        assert await mr._maybe_send_hostile_court_nudge(bot, 7002, author, r1, {"💩"}, "b", now_ts=t0 + 20) is False
        assert not await mr._maybe_send_hostile_court_nudge(bot, 7002, author, r2, {"💩"}, "b", now_ts=t0 + 25)
        assert bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_hot_argument_battle_nudge_threshold_and_pair_cooldown(isolated_test_db):
    db = isolated_test_db
    u1, u2 = 60201, 60202
    mr._PAIR_ARG_HISTORY.clear()
    mr._PAIR_BATTLE_CD.clear()
    mr._USER_BATTLE_NUDGE_CD.clear()
    mr.messages_storage[8001] = {"author_id": u1, "board_id": "b", "content": {}}
    mr.messages_storage[8002] = {"author_id": u2, "board_id": "b", "content": {}}

    bot = MagicMock()
    bot.send_message = AsyncMock()
    t0 = 1_800_000_000.0

    try:
        with (
            patch.object(mr, "get_pool", AsyncMock(return_value=db)),
            patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
            patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
        ):
            # 5 alternating turns: not enough yet
            for i in range(5):
                speaker = u2 if i % 2 == 0 else u1
                reply_to = 8001 if speaker == u2 else 8002
                fired = await mr._maybe_send_hot_argument_battle_nudge(bot, "b", speaker, reply_to, 8100 + i, now_ts=t0 + i * 10)
                assert not fired
            # 6th alternating turn: triggers DM with 0 and 500 stake buttons
            fired6 = await mr._maybe_send_hot_argument_battle_nudge(bot, "b", u1, 8002, 8106, now_ts=t0 + 60)
            assert fired6 is True
            assert bot.send_message.await_count == 1
            cbs = [
                b.callback_data
                for row in bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
                for b in row
            ]
            assert "battle:quick:8106:0" in cbs
            assert "battle:quick:8106:500" in cbs
            # 7th turn within pair cooldown: suppressed
            fired7 = await mr._maybe_send_hot_argument_battle_nudge(bot, "b", u2, 8001, 8107, now_ts=t0 + 70)
            assert fired7 is False
    finally:
        mr.messages_storage.pop(8001, None)
        mr.messages_storage.pop(8002, None)
        mr._PAIR_ARG_HISTORY.clear()
        mr._PAIR_BATTLE_CD.clear()
        mr._USER_BATTLE_NUDGE_CD.clear()


# ---------------------------------------------------------------------------
# 9. Non-lethal meme combat UX audit: shop bulk/repeat buy, 💩×N header,
#    /extinguish grammar, /cure cleanup, victim DM buttons, EN/JP help sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shit_shop_repeat_and_bulk_buy_caps_at_20_and_syncs_cross_board(isolated_test_db):
    db = isolated_test_db
    uid = 50901
    await _seed_user(db, uid, "b", balance=9000.0, posts_count=50, active_items={})
    await _seed_user(db, uid, "a", balance=9000.0, posts_count=50, active_items={})

    from datetime import datetime, timezone
    from shared_state import _DAILY_SHOP_PURCHASES
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _DAILY_SHOP_PURCHASES.pop((uid, "shit", today_str), None)

    rendered_views: list[tuple[str, object, str]] = []

    async def _fake_render(callback, text, kb, category="shop"):
        rendered_views.append((text, kb, category))

    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.db_lock", _DummyLock()),
        patch("main._check_menu_owner", return_value=True),
        patch("main._render_shop_subview", side_effect=_fake_render),
    ):
        # 1) Single click in /shop stays in weapons tab and shows stock 1/20
        cb1 = _make_cb(uid, "shop_buy_shit")
        await main.cb_shop_buy(cb1, board_id="b")
        assert rendered_views[-1][2] == "weapons"
        assert "1/20" in rendered_views[-1][0]
        btn_cbs = [b.callback_data for row in rendered_views[-1][1].inline_keyboard for b in row]
        assert "shop_buy_shit_5" in btn_cbs
        assert (await _get_items(db, uid, "b"))["shit_charges"] == 1
        assert (await _get_items(db, uid, "a"))["shit_charges"] == 1
        assert (await _get_items(db, uid, "a"))["shit_gun"] is True

        # 2) Bulk ×5 click in /shop stacks to 6/20 cross-board
        cb5 = _make_cb(uid, "shop_buy_shit_5")
        await main.cb_shop_buy(cb5, board_id="b")
        assert rendered_views[-1][2] == "weapons"
        assert "6/20" in rendered_views[-1][0]
        assert (await _get_items(db, uid, "b"))["shit_charges"] == 6
        assert (await _get_items(db, uid, "a"))["shit_charges"] == 6

        # 3) /buy говно 20 buys remaining 14, caps at 20/20 cross-board, never overcharges
        msg_buy = _make_msg(uid, "/buy говно 20")
        await main.cmd_buy(msg_buy, board_id="b")
        buy_txt = msg_buy.reply.call_args[0][0]
        assert "14" in buy_txt and "20/20" in buy_txt
        assert (await _get_items(db, uid, "b"))["shit_charges"] == 20
        assert (await _get_items(db, uid, "a"))["shit_charges"] == 20

        # 4) 21st purchase refused without spending more balance
        bal_before = await main.get_user_global_balance(db, uid)
        ok_extra, _err, bal_after = await main.execute_shop_purchase(db, uid, "b", "shit")
        assert ok_extra is False
        assert bal_after == bal_before
    _DAILY_SHOP_PURCHASES.pop((uid, "shit", today_str), None)


@pytest.mark.asyncio
async def test_post_header_renders_shit_stack_multiplier(isolated_test_db):
    import post_helpers

    db = isolated_test_db
    uid = 50910
    now = int(time.time())
    cases = [
        ({"shit_until": now + 3600, "shit_stacks": 1}, 0, "💩 "),
        ({"shit_until": now + 3600, "shit_stacks": 4}, 0, "💩×4 "),
        ({"shit_until": now + 3600, "shit_stacks": 2, "vomit_until": now + 3600}, 0, "💩×2 🤮 "),
        ({"shit_until": now - 10, "shit_stacks": 5}, 0, ""),
        ({"shit_until": "corrupt", "shit_stacks": 5}, 0, ""),
        ({"shit_until": now + 3600, "shit_stacks": 3}, 1, ""),
    ]
    main.board_data.setdefault("b", {"user_settings": {}, "users": {"active": set(), "banned": set()}, "mutes": {}, "shadow_mutes": {}})
    with patch("common.db_pool.get_pool", AsyncMock(return_value=db)):
        for items, iso, expected in cases:
            await _seed_user(db, uid, "b", active_items=items, is_isolated=iso)
            main.board_data["b"].setdefault("user_settings", {})[uid] = {"is_isolated": bool(iso)}
            got = await post_helpers._get_author_prefix(uid, "b")
            assert got == expected, f"items={items} iso={iso} got={got!r} expected={expected!r}"
    main.board_data["b"]["user_settings"].pop(uid, None)


@pytest.mark.asyncio
async def test_extinguish_pluralization_cure_cleans_stacks_and_victim_dm_buttons(isolated_test_db):
    assert main._format_shit_layers_ru(1) == "1 слой"
    assert main._format_shit_layers_ru(2) == "2 слоя"
    assert main._format_shit_layers_ru(4) == "4 слоя"
    assert main._format_shit_layers_ru(5) == "5 слоёв"
    assert main._format_shit_layers_ru(11) == "11 слоёв"
    assert main._format_shit_layers_ru(21) == "21 слой"
    assert main._format_shit_layers_ru(22) == "22 слоя"

    db = isolated_test_db
    attacker, victim = 50920, 50921
    now = int(time.time())
    main._NONLETHAL_CD.clear()

    # /cure cleans stale shit_stacks too
    await _seed_user(db, victim, "b", balance=1000.0, posts_count=40, active_items={"shit_until": now + 1800, "shit_stacks": 3})
    with (
        patch("main.get_pool", AsyncMock(return_value=db)),
        patch("main.db_lock", _DummyLock()),
        patch("main.log_global_event", AsyncMock()),
    ):
        await main.cmd_cure(_make_msg(victim, "/cure"), board_id="b")
    cleaned = await _get_items(db, victim)
    assert "shit_until" not in cleaned and "shit_stacks" not in cleaned

    # /vomit, /flag_ua, /flag_ru, /curse, /schizopill victim DMs include fast_rescue:extinguish
    cmds = [
        (main.cmd_vomit, "vomit_gun", "/vomit"),
        (main.cmd_flag_ua, "flag_ua_gun", "/flag_ua"),
        (main.cmd_flag_ru, "flag_ru_gun", "/flag_ru"),
        (main.cmd_curse, "laxative_gun", "/curse"),
        (main.cmd_schizopill, "schizopill_gun", "/schizopill"),
    ]
    for fn, gun_key, cmd_text in cmds:
        main._NONLETHAL_CD.clear()
        await _seed_user(db, attacker, "b", balance=5000.0, posts_count=50, active_items={gun_key: True})
        await _seed_user(db, victim, "b", balance=5000.0, posts_count=50, active_items={"extinguisher_obep": True, "extinguisher_obep_charges": 2})
        m = _make_msg(attacker, cmd_text, with_reply=True)
        with (
            patch("main.get_pool", AsyncMock(return_value=db)),
            patch("main.db_lock", _DummyLock()),
            patch("main.log_global_event", AsyncMock()),
            patch("main.get_author_id_by_reply", AsyncMock(return_value=victim)),
            patch("main.is_admin", return_value=False),
            patch("main.handle_attack_abuse_check", AsyncMock(return_value=False)),
        ):
            await fn(m, board_id="b")
        assert m.bot.send_message.await_count == 1, f"{cmd_text} did not DM victim"
        markup = m.bot.send_message.call_args.kwargs.get("reply_markup")
        assert markup is not None, f"{cmd_text} DM missing quick-rescue buttons"
        cbs = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert "fast_rescue:extinguish" in cbs, f"{cmd_text} DM missing fast_rescue:extinguish: {cbs}"
        assert "fast_rescue:clean_pills" in cbs, f"{cmd_text} DM missing fast_rescue:clean_pills: {cbs}"


def test_help_text_en_jp_and_broadcast_synced_with_meme_combat_buff():
    import help_text
    import reaction_broadcast_engine

    en = help_text.HELP_HUB_PAGES_EN["actions"]
    jp = help_text.HELP_HUB_PAGES_JP["actions"]
    for tok in ("/extinguish", "💩×N", "/buy shit 5", "3s CD", "10s CD", "/flag_ru", "/flag_ua", "3–6", "(reply)", "/chad_hit"):
        assert (tok.lower() in en.lower() if tok == "(reply)" else tok in en), f"Missing {tok!r} in EN actions help"
    for tok in ("/extinguish", "💩×N", "/buy shit 5", "CD 3秒", "CD 10秒", "/flag_ru", "/flag_ua", "3〜6", "自分不可"):
        assert tok in jp, f"Missing {tok!r} in JP actions help"
    assert any("💩×2" in t and "/buy говно 5" in t and "/extinguish" in t for t in reaction_broadcast_engine.REACTION_MOTIVATION_TEXTS)
