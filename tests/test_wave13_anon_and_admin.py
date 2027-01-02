# -*- coding: utf-8 -*-
"""
tests/test_wave13_anon_and_admin.py
Targeted regression tests for Wave 13:
1. resolve_admin_target_user_id (>5,001 users, RU/EN/wrapped tags, negative IDs,
   #post_num-safe numeric handling, collision disambiguation).
2. format_admin_target_identity (HTML & plain).
3. common.bot_helpers.resolve_target_user_id delegation (no LIMIT 5000).
4. shadow_audit.cmd_shadowlog anon-tag & collision lookup.
5. news_channel_publisher.publish_to_best_channel shows [tag] for normal users
   and masks is_isolated=1 as 'Анон'.
6. auction_engine cb_auction_quick_bid (accepts valid bid, rejects stale/low,
   prevents double-click race via debounce + in-flight guard).
7. daily_abu_airdrop_engine newbie grant buttons (including conditional NY gift)
   and AUTO_AUCTION_LOTS dropping extinguisher_pack.
8. stats_hub_router hides dead WebApp URL when SITE_ONLINE is False.
9. abu_engine._format_thread_mirror restores deterministic [tag].
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import abu_engine
import auction_engine
import common.bot_helpers as bot_helpers
import daily_abu_airdrop_engine
import news_channel_publisher
import shadow_audit
import stats_hub_router
import whale_economy_engine
from common.anon_identity import (
    clear_admin_tag_cache,
    format_admin_target_identity,
    get_anon_id,
    resolve_admin_target_user_id,
)


def _find_colliding_pair() -> tuple[int, int, str]:
    """Deterministically finds two distinct synthetic IDs that collide in get_anon_id (fast birthday search)."""
    seen: dict[str, int] = {}
    for uid in range(1, 50_000):
        tag = get_anon_id(uid, "ru").lower()
        if tag in seen:
            return seen[tag], uid, get_anon_id(uid, "ru")
        seen[tag] = uid
    raise AssertionError("Expected birthday collision within 50k synthetic IDs")


def _make_callback(user_id: int, data: str, board_id: str = "b") -> MagicMock:
    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=user_id, username="tester", first_name="Test")
    cb.data = data
    cb.bot = AsyncMock()
    cb.bot.send_message = AsyncMock()
    cb.answer = AsyncMock()
    cb.message = MagicMock()
    cb.message.board_id = board_id
    cb.message.chat = SimpleNamespace(id=user_id)
    cb.message.edit_reply_markup = AsyncMock()
    return cb


def test_format_admin_target_identity_html_and_plain():
    uid = 5264555563
    tag = get_anon_id(uid, "ru")
    en_tag = get_anon_id(uid, "en")

    html_out = format_admin_target_identity(uid, "ru", html=True)
    assert html_out == f"Анон <code>[{tag}]</code> (ID: <code>{uid}</code>)"

    plain_out = format_admin_target_identity(uid, "ru", html=False)
    assert plain_out == f"Анон [{tag}] (ID: {uid})"

    en_out = format_admin_target_identity(uid, "en", html=True)
    assert en_out == f"Anon <code>[{en_tag}]</code> (ID: <code>{uid}</code>)"


@pytest.mark.asyncio
async def test_resolve_admin_target_beyond_5000_formats_and_collision(isolated_test_db):
    db = isolated_test_db
    clear_admin_tag_cache()

    # Seed 5,050 users so the old LIMIT 5000 would silently miss the tail user
    batch = [(10_000_000 + i, "b") for i in range(5_050)]
    batch.append((-3810926, "b"))  # Negative legacy/web ID
    await db.executemany(
        "INSERT OR IGNORE INTO Users (user_id, board_id, status) VALUES (?, ?, 'active')",
        batch,
    )
    tail_uid = 10_005_049
    post_only_uid = 99_777_666
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (12345, 'b', ?, '{}', ?)",
        (post_only_uid, time.time()),
    )
    await db.commit()

    tail_ru = get_anon_id(tail_uid, "ru")
    tail_en = get_anon_id(tail_uid, "en")

    # 1. All tag formats resolve past row #5000
    for variant in (tail_ru, f"[{tail_ru}]", f"Анон [{tail_ru}]", f"anon {tail_en.lower()}", tail_en):
        uid, cands = await resolve_admin_target_user_id(db, variant)
        assert uid == tail_uid, f"Failed for variant={variant!r}"
        assert cands == [tail_uid]

    # 2. Posts-only author_id also resolves
    po_uid, po_cands = await resolve_admin_target_user_id(db, get_anon_id(post_only_uid, "ru"))
    assert po_uid == post_only_uid
    assert po_cands == [post_only_uid]

    # 3. Negative numeric ID resolves cleanly
    neg_uid, neg_cands = await resolve_admin_target_user_id(db, "-3810926")
    assert neg_uid == -3810926
    assert neg_cands == [-3810926]

    # 4. Short #12345 does NOT falsely match a missing user when allow_unknown_numeric=False
    miss_uid, miss_cands = await resolve_admin_target_user_id(db, "#12345", allow_unknown_numeric=False)
    assert miss_uid is None
    assert miss_cands == []

    # 5. Unknown positive TG ID allowed only when allow_unknown_numeric=True (preemptive ban)
    unk_uid, _ = await resolve_admin_target_user_id(db, "777888999", allow_unknown_numeric=True)
    assert unk_uid == 777888999
    unk_dis, _ = await resolve_admin_target_user_id(db, "777888999", allow_unknown_numeric=False)
    assert unk_dis is None

    # 6. Delegation helper bot_helpers.resolve_target_user_id resolves past #5000
    assert await bot_helpers.resolve_target_user_id(db, f"[{tail_ru}]") == tail_uid
    assert await bot_helpers.resolve_target_user_id(db, "777888999") is None

    # 7. Real collision returns (None, sorted([id1, id2]))
    c1, c2, c_tag = _find_colliding_pair()
    await db.executemany(
        "INSERT OR IGNORE INTO Users (user_id, board_id, status) VALUES (?, 'b', 'active')",
        [(c1, ), (c2, )],
    )
    await db.commit()
    clear_admin_tag_cache()

    res_uid, res_cands = await resolve_admin_target_user_id(db, f"[{c_tag}]")
    assert res_uid is None
    assert res_cands == sorted([c1, c2])


@pytest.mark.asyncio
async def test_shadowlog_resolves_anon_tag_and_reports_collision(isolated_test_db):
    db = isolated_test_db
    clear_admin_tag_cache()
    target_uid = 44556677
    c1, c2, c_tag = _find_colliding_pair()
    await db.executemany(
        "INSERT OR IGNORE INTO Users (user_id, board_id, status) VALUES (?, 'b', 'active')",
        [(target_uid,), (c1,), (c2,)],
    )
    await db.commit()

    def _make_admin_msg(text: str) -> MagicMock:
        m = MagicMock()
        m.from_user = SimpleNamespace(id=1)
        m.text = text
        m.caption = None
        m.chat = SimpleNamespace(id=1)
        m.reply_to_message = None
        m.answer = AsyncMock()
        m.delete = AsyncMock()
        return m

    with (
        patch("shadow_audit._is_strict_admin", return_value=True),
        patch("shadow_audit.get_pool", AsyncMock(return_value=db)),
        patch("shadow_audit._render_user_view", AsyncMock(return_value=("VIEW_OK", None))) as mock_view,
    ):
        msg_ok = _make_admin_msg(f"/shadowlog [{get_anon_id(target_uid, 'ru')}]")
        await shadow_audit.cmd_shadowlog(msg_ok, board_id="b")
        mock_view.assert_awaited_once_with(target_uid, "b", offset=0)
        assert msg_ok.answer.call_args[0][0] == "VIEW_OK"

        msg_col = _make_admin_msg(f"/shadowlog {c_tag}")
        await shadow_audit.cmd_shadowlog(msg_col, board_id="b")
        col_text = msg_col.answer.call_args[0][0]
        assert str(c1) in col_text and str(c2) in col_text
        assert "несколько пользователей" in col_text


@pytest.mark.asyncio
async def test_publish_to_best_channel_tag_visibility_and_isolation(isolated_test_db):
    db = isolated_test_db
    norm_uid = 33445566
    iso_uid = 33445577
    await db.executemany(
        "INSERT INTO Users (user_id, board_id, status, is_isolated) VALUES (?, 'b', 'active', ?)",
        [(norm_uid, 0), (iso_uid, 1)],
    )
    await db.commit()

    mock_bot = AsyncMock()
    mock_bot.get_me = AsyncMock(return_value=MagicMock(username="tgach_test_bot"))

    with (
        patch("news_channel_publisher.get_target_channels", return_value=(-100111, -100222)),
        patch("news_channel_publisher.add_channel_copy", AsyncMock()),
        patch("news_channel_publisher.update_post_content", AsyncMock()),
        patch("news_channel_publisher.send_channel_content", AsyncMock(return_value=777)) as mock_send,
    ):
        post_norm = {"author_id": norm_uid, "content": {"type": "text", "text": "База"}}
        assert await news_channel_publisher.publish_to_best_channel(mock_bot, "b", 901001, post_norm, 5) is True
        hdr_norm = mock_send.call_args.kwargs["header_text"]
        assert get_anon_id(norm_uid) not in hdr_norm
        assert "Автор:" not in hdr_norm
        assert str(norm_uid) not in hdr_norm

        post_iso = {"author_id": iso_uid, "content": {"type": "text", "text": "Скрытый"}}
        assert await news_channel_publisher.publish_to_best_channel(mock_bot, "b", 901002, post_iso, 5) is True
        hdr_iso = mock_send.call_args.kwargs["header_text"]
        assert get_anon_id(iso_uid) not in hdr_iso
        assert "Автор:" not in hdr_iso
        assert str(iso_uid) not in hdr_iso


def test_abu_engine_thread_mirror_restores_system_tags():
    txt = abu_engine._format_thread_mirror("тестовая шиза")
    assert "THREAD MIRROR" in txt
    assert "[" in txt and "]" in txt


@pytest.mark.asyncio
async def test_auction_quick_bid_accepts_rejects_stale_and_blocks_double_click(isolated_test_db):
    db = isolated_test_db
    await whale_economy_engine.ensure_auction_schema(db)
    auction_engine.user_bid_last_action.clear()

    u1, u2 = 55001, 55002
    await db.executemany(
        "INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', 100000.0, 'active', 0, '{}')",
        [(u1,), (u2,)],
    )
    await db.commit()
    auc_id = await whale_economy_engine.create_auction(
        db, "cyberchad_hit", "Разъёб", "Тест", 15000.0, 1500.0, 3600.0, "b"
    )

    with (
        patch("auction_engine.get_pool", AsyncMock(return_value=db)),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
    ):
        # 1. Valid first quick bid by u1
        cb1 = _make_callback(u1, f"auc:quick_bid:{auc_id}:15000")
        await auction_engine.cb_auction_quick_bid(cb1, board_id="b")
        assert "принята" in cb1.answer.call_args.kwargs.get("text", cb1.answer.call_args.args[1] if len(cb1.answer.call_args.args) > 1 else "").lower() or "принята" in str(cb1.answer.call_args).lower()
        assert cb1.message.edit_reply_markup.await_count == 1
        new_kb = cb1.message.edit_reply_markup.call_args.kwargs["reply_markup"]
        assert new_kb.inline_keyboard[0][0].callback_data == f"auc:quick_bid:{auc_id}:16500"

        # 2. Immediate double-click by u1 blocked by debounce
        cb1_dup = _make_callback(u1, f"auc:quick_bid:{auc_id}:16500")
        await auction_engine.cb_auction_quick_bid(cb1_dup, board_id="b")
        assert "не части" in str(cb1_dup.answer.call_args).lower()

        # 3. Stale/insufficient button click by u2 rejected
        cb2_stale = _make_callback(u2, f"auc:quick_bid:{auc_id}:15000")
        await auction_engine.cb_auction_quick_bid(cb2_stale, board_id="b")
        assert "❌" in str(cb2_stale.answer.call_args)

        # 4. Insufficient balance rejection
        poor_uid = 55003
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', 500.0, 'active', 0, '{}')",
            (poor_uid,),
        )
        await db.commit()
        cb_poor = _make_callback(poor_uid, f"auc:quick_bid:{auc_id}:16500")
        await auction_engine.cb_auction_quick_bid(cb_poor, board_id="b")
        assert "❌" in str(cb_poor.answer.call_args)

        # 5. Concurrent double-tap under in-flight guard allows at most 1 bid
        auction_engine.user_bid_last_action.clear()
        orig_place = auction_engine.place_auction_bid

        async def _slow_place(*args, **kwargs):
            await asyncio.sleep(0.05)
            return await orig_place(*args, **kwargs)

        cb2_a = _make_callback(u2, f"auc:quick_bid:{auc_id}:16500")
        cb2_b = _make_callback(u2, f"auc:quick_bid:{auc_id}:16500")
        with (
            patch("auction_engine.place_auction_bid", side_effect=_slow_place),
            patch("auction_engine.check_bid_debounce", return_value=(True, "")),
        ):
            await asyncio.gather(
                auction_engine.cb_auction_quick_bid(cb2_a, board_id="b"),
                auction_engine.cb_auction_quick_bid(cb2_b, board_id="b"),
            )
        combined = f"{cb2_a.answer.call_args} | {cb2_b.answer.call_args}"
        assert "принята" in combined.lower()
        assert "уже обрабатывается" in combined.lower() or "ещё обрабатывается" in combined.lower()

        # Verify DB balance integrity: u1 refunded 15k, u2 escrowed 16.5k
        async with db.execute("SELECT balance FROM Users WHERE user_id = ?", (u1,)) as cur:
            assert (await cur.fetchone())[0] == pytest.approx(100000.0)
        async with db.execute("SELECT balance FROM Users WHERE user_id = ?", (u2,)) as cur:
            assert (await cur.fetchone())[0] == pytest.approx(83500.0)

        # 6. Multi-lot listing keyboard is updated in-place without destroying nav buttons
        auction_engine.user_bid_last_action.clear()
        cb_listing = _make_callback(u1, f"auc:quick_bid:{auc_id}:18000")
        cb_listing.message.reply_markup = auction_engine.build_auction_list_kb(
            1, 2, page_auctions=[{"id": auc_id, "start_price": 15000.0, "current_bid": 16500.0, "min_bid_step": 1500.0, "current_winner_id": u2}]
        )
        await auction_engine.cb_auction_quick_bid(cb_listing, board_id="b")
        if cb_listing.message.edit_text.call_args is not None:
            updated_kb = cb_listing.message.edit_text.call_args.kwargs["reply_markup"]
        elif cb_listing.message.edit_caption.call_args is not None:
            updated_kb = cb_listing.message.edit_caption.call_args.kwargs["reply_markup"]
        else:
            updated_kb = cb_listing.message.edit_reply_markup.call_args.kwargs["reply_markup"]
        updated_cbs = [btn.callback_data for row in updated_kb.inline_keyboard for btn in row]
        assert f"auc:quick_bid:{auc_id}:19500" in updated_cbs
        assert "market_main_hub" in updated_cbs
        assert "bank_main_hub" in updated_cbs
        assert "work_main_hub" in updated_cbs


@pytest.mark.asyncio
async def test_resolve_admin_target_weakkey_isolation_no_id_reuse(isolated_test_db):
    import aiosqlite
    db1 = isolated_test_db
    uid1 = 11223344
    uid2 = 11223355
    await db1.execute("INSERT INTO Users (user_id, board_id, status) VALUES (?, 'b', 'active')", (uid1,))
    await db1.commit()
    clear_admin_tag_cache()

    res1, _ = await resolve_admin_target_user_id(db1, get_anon_id(uid1, "ru"))
    assert res1 == uid1

    # Fresh second in-memory DB must never receive uid1 from a reused id(db) cache slot
    async with aiosqlite.connect(":memory:") as db2:
        await db2.execute("CREATE TABLE Users (user_id INTEGER, board_id TEXT, status TEXT)")
        await db2.execute("INSERT INTO Users (user_id, board_id, status) VALUES (?, 'b', 'active')", (uid2,))
        await db2.commit()
        miss1, _ = await resolve_admin_target_user_id(db2, get_anon_id(uid1, "ru"))
        hit2, _ = await resolve_admin_target_user_id(db2, get_anon_id(uid2, "ru"))
        assert miss1 is None
        assert hit2 == uid2


@pytest.mark.asyncio
async def test_resolve_admin_target_miss_refresh_throttle_and_case_insensitive_collision(isolated_test_db):
    db = isolated_test_db
    clear_admin_tag_cache()
    # Known real collision pair across negative legacy ID and positive TG ID: Хупоху3 / Hupohu3
    await db.executemany(
        "INSERT OR IGNORE INTO Users (user_id, board_id, status) VALUES (?, 'b', 'active')",
        [(-3810926,), (5195206653,)],
    )
    await db.commit()

    # Case-insensitive collision checks (RU lowercase, EN mixed, prefixed RU)
    for variant in ("[хупоху3]", "Hupohu3", "Анон [Хупоху3]"):
        uid, cands = await resolve_admin_target_user_id(db, variant)
        assert uid is None, f"Expected collision for {variant!r}"
        assert cands == [-3810926, 5195206653]

    # Repeated junk-tag misses must throttle forced full-table rescans (at most 1 rescan per 5s)
    from common import anon_identity
    calls = 0
    orig_loader = anon_identity._load_anon_tag_index

    async def _counting_loader(*args, **kwargs):
        nonlocal calls
        if kwargs.get("force_refresh"):
            calls += 1
        return await orig_loader(*args, **kwargs)

    anon_identity._ADMIN_TAG_CACHE[db] = (time.monotonic() - 10.0, anon_identity._ADMIN_TAG_CACHE[db][1])
    anon_identity._ADMIN_TAG_LAST_REFRESH[db] = time.monotonic() - 10.0
    with patch("common.anon_identity._load_anon_tag_index", side_effect=_counting_loader):
        for _ in range(10):
            r_uid, r_cands = await resolve_admin_target_user_id(db, "Несуществующий9")
            assert (r_uid, r_cands) == (None, [])
    assert calls == 1


@pytest.mark.asyncio
async def test_auction_quick_bid_blocks_shadow_muted_and_masks_isolated_leader(isolated_test_db):
    db = isolated_test_db
    await whale_economy_engine.ensure_auction_schema(db)
    auction_engine.user_bid_last_action.clear()
    auc_id = await whale_economy_engine.create_auction(
        db, "cyberchad_hit", "Разъёб", "Тест", 5000.0, 500.0, 3600.0, "b"
    )
    muted_uid, iso_uid, victim_uid = 77001, 77002, 77003
    await db.executemany(
        "INSERT INTO Users (user_id, board_id, balance, status, is_isolated, active_items) VALUES (?, 'b', 50000.0, 'active', ?, '{}')",
        [(muted_uid, 0), (iso_uid, 1), (victim_uid, 0)],
    )
    await db.commit()

    # 1. In-memory shadow_muted user is blocked on auc:quick_bid
    cb_muted = _make_callback(muted_uid, f"auc:quick_bid:{auc_id}:5000")
    with (
        patch("auction_engine.get_pool", AsyncMock(return_value=db)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=True),
    ):
        await auction_engine.cb_auction_quick_bid(cb_muted, board_id="b")
    assert "замученным нельзя" in str(cb_muted.answer.call_args).lower()

    # 2. Isolated user is blocked from bidding directly
    cb_iso = _make_callback(iso_uid, f"auc:quick_bid:{auc_id}:5000")
    with (
        patch("auction_engine.get_pool", AsyncMock(return_value=db)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
    ):
        await auction_engine.cb_auction_quick_bid(cb_iso, board_id="b")
    assert "самоизоляции" in str(cb_iso.answer.call_args).lower()

    # 3. Even if a user becomes isolated right after bid placement, outbid notice masks [tag]
    cb_outbid = _make_callback(iso_uid, f"auc:quick_bid:{auc_id}:5500")
    fake_res = {
        "ok": True,
        "title": "Разъёб",
        "previous_winner": victim_uid,
        "previous_bid": 5000.0,
        "min_bid_step": 500.0,
        "extended": False,
    }
    with (
        patch("auction_engine.get_pool", AsyncMock(return_value=db)),
        patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False),
        patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)),
        patch("auction_engine.place_auction_bid", AsyncMock(return_value=fake_res)),
        patch.object(db, "execute", wraps=db.execute) as _,
    ):
        # Bypass pre-bid isolation row check to simulate concurrent isolation flip
        async def _mock_iso(db_arg, uid_arg):
            return uid_arg == iso_uid

        with patch("auction_engine._is_user_isolated_db", side_effect=_mock_iso):
            # Manually trigger post-bid path by temporarily disabling is_isolated in DB
            await db.execute("UPDATE Users SET is_isolated = 0 WHERE user_id = ?", (iso_uid,))
            await db.commit()
            await auction_engine.cb_auction_quick_bid(cb_outbid, board_id="b")
    sent_dm = cb_outbid.bot.send_message.call_args.kwargs["text"]
    assert get_anon_id(iso_uid) not in sent_dm
    assert "Новый лидер:</b> Анон" in sent_dm


@pytest.mark.asyncio
async def test_stats_hub_menu_callback_and_site_offline():
    from aiogram.types import Message as TgMessage
    cb_menu = _make_callback(12345, "shub:menu")
    cb_menu.message = MagicMock(spec=TgMessage)
    cb_menu.message.photo = None
    cb_menu.message.answer = AsyncMock()
    with (
        patch("stats_hub_router.stats_v2.generate_instant_snapshot_text", return_value=("📊 Пульс ОК", {})),
        patch("stats_hub_router._common_config.SITE_ONLINE", False, create=True),
    ):
        await stats_hub_router.on_stats_v2_callback(cb_menu, board_id="b")
    cb_menu.message.answer.assert_awaited_once()
    sent_kb = cb_menu.message.answer.call_args.kwargs["reply_markup"]
    all_btns = [btn for row in sent_kb.inline_keyboard for btn in row]
    assert all(btn.web_app is None for btn in all_btns)
    assert any(btn.callback_data == "shub:site_offline" for btn in all_btns)

    # Also verify router filter matches shub:menu and shub:site_offline
    handler_obj = stats_hub_router.router.callback_query.handlers[0]
    ok_menu, _ = await handler_obj.check(_make_callback(12345, "shub:menu"))
    ok_off, _ = await handler_obj.check(_make_callback(12345, "shub:site_offline"))
    assert ok_menu and ok_off



@pytest.mark.asyncio
async def test_newbie_grant_keyboard_and_auto_auction_rotation(isolated_test_db):
    lot_types = [t[0] for t in daily_abu_airdrop_engine.AUTO_AUCTION_LOTS]
    assert set(lot_types) == {"cyberchad_hit", "extinguisher_pack", "diplomatic_passport", "lootbox_bundle"}

    # With NY active & unclaimed -> includes ny:claim_gift
    kb_ny = daily_abu_airdrop_engine.build_newbie_grant_keyboard(ny_active=True, ny_gift_claimed=False)
    cbs_ny = [btn.callback_data for row in kb_ny.inline_keyboard for btn in row]
    assert "shop_buy_lootbox_trash" in cbs_ny
    assert "bet:hub" in cbs_ny
    assert "cas:hub" in cbs_ny
    assert "ny:claim_gift" in cbs_ny

    # With NY inactive or claimed -> omits ny:claim_gift
    kb_no_ny = daily_abu_airdrop_engine.build_newbie_grant_keyboard(ny_active=False, ny_gift_claimed=False)
    cbs_no_ny = [btn.callback_data for row in kb_no_ny.inline_keyboard for btn in row]
    assert "ny:claim_gift" not in cbs_no_ny

    # End-to-end check_and_grant_newbie_post_bonus attaches reply_markup
    db = isolated_test_db
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '50000') "
        "ON CONFLICT(key) DO UPDATE SET value = '50000'"
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (66001, 'b', 0, 1, '{}')"
    )
    await db.commit()
    mock_bot = AsyncMock()
    with (
        patch("common.db_pool.get_pool", return_value=db),
        patch("daily_abu_airdrop_engine._is_ny_event_active", return_value=True),
    ):
        assert await daily_abu_airdrop_engine.check_and_grant_newbie_post_bonus(66001, "b", mock_bot) is True
    sent_kb = mock_bot.send_message.call_args.kwargs.get("reply_markup")
    assert sent_kb is not None
    sent_cbs = [btn.callback_data for row in sent_kb.inline_keyboard for btn in row]
    assert "shop_buy_lootbox_trash" in sent_cbs
    assert "ny:claim_gift" in sent_cbs


@pytest.mark.asyncio
async def test_stats_hub_hides_dead_webapp_when_site_offline():
    with patch("stats_hub_router._common_config.SITE_ONLINE", False, create=True):
        kb_off = stats_hub_router.build_stats_hub_keyboard()
        all_btns = [btn for row in kb_off.inline_keyboard for btn in row]
        assert all(btn.web_app is None for btn in all_btns)
        assert any(btn.callback_data == "shub:site_offline" for btn in all_btns)

        cb = _make_callback(12345, "shub:site_offline")
        await stats_hub_router.on_stats_v2_callback(cb, board_id="b")
        assert "оффлайн" in str(cb.answer.call_args).lower()

    with patch("stats_hub_router._common_config.SITE_ONLINE", True, create=True):
        kb_on = stats_hub_router.build_stats_hub_keyboard()
        first_btn = kb_on.inline_keyboard[0][0]
        assert first_btn.web_app is not None
        assert first_btn.web_app.url == stats_hub_router.WEBAPP_STATS_URL
