import asyncio
import os
import sqlite3
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import abu_engine
import common.bot_helpers as bot_helpers
import common.database as cdb
import daily_digest
import delivery_manager
import drop_engine
import help_text
import leaderboard_card
import news_channel_publisher
import post_helpers
import shared_state
import user_manager
from site_tgach import main as site_main


@pytest.mark.asyncio
async def test_update_user_settings_upsert_global_and_media_bans(isolated_test_db):
    await isolated_test_db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('sex', 'Sex', 'test')")
    await isolated_test_db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('tech', 'Tech', 'test')")
    await isolated_test_db.commit()

    uid = 881001
    # Row doesn't exist yet -> INSERT OR IGNORE + UPDATE must succeed and return True
    ok = await cdb.update_user_settings_db(uid, "b", shadow_media=1)
    assert ok is True
    await cdb.add_or_activate_user(uid, "sex")

    # Board-scoped update does not bleed to /sex/
    bans_sex_before = await cdb.get_user_media_bans(uid, "sex")
    assert bans_sex_before["shadow_ban_media"] is False
    # Global MAX view sees media ban across boards
    assert (await cdb.get_user_media_bans(uid))["shadow_ban_media"] is True

    # global_scope=True updates ALL user rows
    ok_g = await cdb.update_user_settings_db(uid, "b", shadow_gif=1, global_scope=True)
    assert ok_g is True
    assert (await cdb.get_user_media_bans(uid, "b"))["shadow_ban_gif"] is True
    assert (await cdb.get_user_media_bans(uid, "sex"))["shadow_ban_gif"] is True

    # Isolated helper
    uid_iso = 881002
    await cdb.update_user_settings_db(uid_iso, "tech", is_isolated=1)
    assert await cdb.get_isolated_user_ids([uid, uid_iso, 999999]) == {uid_iso}


@pytest.mark.asyncio
async def test_broadcast_queue_cleanup_3d_sent_only(isolated_test_db):
    now = time.time()
    for pnum in (9101, 9102, 9103):
        await isolated_test_db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', 1, '{}', ?)",
            (pnum, now - 5 * 86400),
        )
    # 9101: sent, 4d old -> delete
    await isolated_test_db.execute("INSERT INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (9101, ?, 1)", (now - 4 * 86400,))
    # 9102: sent, 1h old -> keep
    await isolated_test_db.execute("INSERT INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (9102, ?, 1)", (now - 3600,))
    # 9103: unsent, 4d old -> keep
    await isolated_test_db.execute("INSERT INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (9103, ?, 0)", (now - 4 * 86400,))
    await isolated_test_db.commit()

    deleted = await cdb.clean_old_broadcast_queue(retention_days=3)
    assert deleted == 1
    async with isolated_test_db.execute("SELECT post_num FROM BroadcastQueue ORDER BY post_num") as cur:
        left = [r[0] for r in await cur.fetchall()]
    assert left == [9102, 9103]


@pytest.mark.asyncio
async def test_tax_holiday_wealth_and_win_tax(isolated_test_db, monkeypatch):
    monkeypatch.setenv("TAX_HOLIDAY_FORCE", "1")
    assert cdb.calculate_daily_wealth_tax(500_000.0) == 0.0
    assert cdb.calculate_daily_wealth_tax(500_000.0, respect_holiday=False) > 0.0
    assert cdb.calculate_win_tax(500_000.0) == (0.0, 500_000.0)
    assert cdb.calculate_win_tax(500_000.0, respect_holiday=False)[0] > 0.0

    await isolated_test_db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (882001, 'b', 500000.0)")
    await isolated_test_db.commit()
    # current_ts=None respects tax holiday
    aff, burned, details = await cdb.apply_daily_wealth_tax(isolated_test_db)
    assert (aff, burned, details) == (0, 0.0, [])
    # explicit fixed current_ts does NOT apply tax holiday unless respect_holiday=True
    aff2, burned2, _ = await cdb.apply_daily_wealth_tax(isolated_test_db, current_ts=1790000000.0)
    assert aff2 == 1 and burned2 > 0.0


@pytest.mark.asyncio
async def test_duel_rake_tax_holiday(isolated_test_db, monkeypatch):
    ch_id, op_id = 883001, 883002
    await isolated_test_db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 200000.0)", (ch_id,))
    await isolated_test_db.execute("INSERT INTO Users (user_id, board_id, balance) VALUES (?, 'b', 200000.0)", (op_id,))
    await isolated_test_db.commit()

    monkeypatch.setenv("TAX_HOLIDAY_FORCE", "1")
    # 1) Pot = 20_000 (<= 50_000) -> 0 rake during tax holiday
    shared_state._active_duels[ch_id] = {
        "amount": 10_000,
        "board_id": "b",
        "escrowed": False,
        "ts": time.time(),
        "broadcast_msgs": [],
    }
    msg = MagicMock()
    msg.from_user = SimpleNamespace(id=op_id)
    msg.bot = None
    msg.answer = AsyncMock()
    with patch("common.bot_helpers.random.choice", return_value=op_id), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        await bot_helpers.accept_duel_logic(msg, ch_id, "b", user_id=op_id)

    op_bal_1 = await cdb.get_user_global_balance(isolated_test_db, op_id)
    assert op_bal_1 == 210_200.0  # +10_000 (0% rake) + 200 ach_duel_win
    async with isolated_test_db.execute("SELECT value FROM GlobalStats WHERE key = 'abu_yacht_fund'") as cur:
        fund_row = await cur.fetchone()
    assert fund_row is None or float(fund_row[0]) == 0.0

    # 2) Pot = 60_000 (> 50_000) -> 5% rake MUST STILL burn even during tax holiday
    shared_state._active_duels[ch_id] = {
        "amount": 30_000,
        "board_id": "b",
        "escrowed": False,
        "ts": time.time(),
        "broadcast_msgs": [],
    }
    with patch("common.bot_helpers.random.choice", return_value=op_id), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("common.bot_helpers.check_user_is_muted", AsyncMock(return_value=False)):
        await bot_helpers.accept_duel_logic(msg, ch_id, "b", user_id=op_id)

    op_bal_2 = await cdb.get_user_global_balance(isolated_test_db, op_id)
    assert op_bal_2 == 238_700.0  # 210_200 + 30_000 - 1_500 rake
    async with isolated_test_db.execute("SELECT value FROM GlobalStats WHERE key = 'abu_yacht_fund'") as cur:
        fund_row_2 = await cur.fetchone()
    assert fund_row_2 is not None and float(fund_row_2[0]) == 1500.0


@pytest.mark.asyncio
async def test_ny_header_and_bounded_media_cache(monkeypatch):
    assert isinstance(post_helpers._MEDIA_DESC_CACHE, shared_state.BoundedDict)
    assert post_helpers._MEDIA_DESC_CACHE.max_size == 10000

    monkeypatch.setenv("NY_EVENT_ENABLED", "1")
    monkeypatch.setenv("NY_EVENT_UNTIL", "2027-01-07T04:00:00Z")
    with patch("post_helpers._get_author_prefix", AsyncMock(return_value="")):
        sys_hdr = await post_helpers.format_header("b", 555, 0, "ru", is_system=True)
        assert sys_hdr.startswith("\u2060")
        assert "Пост №555" in sys_hdr
        assert not any(s in sys_hdr for s in post_helpers._NY_SYMBOLS)
        assert not any(p in sys_hdr for p in post_helpers._NY_PREFIXES_RU)

        headers = [await post_helpers.format_header("b", 600 + i, 42, "ru", is_system=False) for i in range(400)]
        assert all(h.startswith("\u2060") and f"Пост №{600 + i}" in h for i, h in enumerate(headers))
        sym_hits = sum(any(s in h for s in post_helpers._NY_SYMBOLS) for h in headers)
        assert 15 < sym_hits < 95


@pytest.mark.asyncio
async def test_delivery_media_group_shadow_gif_document(isolated_test_db):
    uid = 884001
    board_id = "b"
    shared_state.board_data[board_id] = {
        "shadow_mutes": {},
        "users": {"active": {uid}, "banned": set()},
        "user_settings": {uid: {"shadow_media": False, "shadow_gif": True}},
    }
    group = {
        "author_id": uid,
        "board_id": board_id,
        "stream": "ru",
        "caption": "hello",
        "media": [{"type": "document", "file_id": "doc_gif", "mime_type": "image/gif", "filename": "anim.bin"}],
    }
    with patch("delivery_manager.is_admin", return_value=False), \
         patch("common.database.is_shadow_muted", AsyncMock(return_value=False)), \
         patch("handlers.message_router.build_quick_quote_info", AsyncMock(return_value=None)), \
         patch("handlers.message_router.process_shadow_reject", AsyncMock()) as mock_rej, \
         patch("delivery_manager.process_new_post", AsyncMock()) as mock_post:
        await delivery_manager.process_complete_media_group("mg_gif_1", group, MagicMock())
    mock_rej.assert_awaited_once()
    assert mock_rej.call_args[0][0].drop_source == "mediagroup:shadow_gif"
    mock_post.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_old_post_reply_author_db_fallback(isolated_test_db):
    import json
    parent_num, child_num = 9201, 9202
    parent_author = 885001
    recipient = 885002
    now = time.time()
    await isolated_test_db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', ?, ?, ?)",
        (parent_num, parent_author, json.dumps({"type": "text", "text": "parent", "header": "Пост №9201"}), now - 100),
    )
    await isolated_test_db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', 885003, ?, ?)",
        (child_num, json.dumps({"type": "text", "text": "reply text", "header": "Пост №9202", "reply_to_post": parent_num}), now),
    )
    await isolated_test_db.execute(
        "INSERT INTO PostCopies (post_num, recipient_id, message_id) VALUES (?, ?, 777)",
        (child_num, recipient),
    )
    await isolated_test_db.commit()

    shared_state.messages_storage.clear()
    shared_state.post_to_messages.clear()

    with patch("delivery_manager._format_message_body", AsyncMock(return_value="body")) as mock_fmt:
        bot = MagicMock()
        bot.edit_message_text = AsyncMock()
        await delivery_manager.edit_post_for_all_recipients(child_num, bot)
    assert mock_fmt.await_count == 1
    assert mock_fmt.call_args.kwargs["reply_to_post_author_id"] == parent_author


@pytest.mark.asyncio
async def test_drop_engine_masks_raw_user_id_and_donor_name(isolated_test_db):
    drop_id = "test_drop_mask_1"
    rec = drop_engine.DropRecord(
        drop_id=drop_id,
        donor_id=886001,
        donor_name="SecretDonor123",
        board_id="b",
        amount=100,
        created_at=time.time() - 60,
        expires_at=time.time() + 600,
        status="claimed",
        claimed_by=886002,
        claimed_name=None,
    )
    drop_engine.active_drops[drop_id] = rec
    try:
        ok, msg, _ = await drop_engine.claim_money_drop(drop_id, 886003, "A", "b", shared_state.asyncio.Lock(), isolated_test_db)
        assert ok is False
        assert "886002" not in msg
        assert "другой анон" in msg
    finally:
        drop_engine.active_drops.pop(drop_id, None)


@pytest.mark.asyncio
async def test_isolation_masking_and_leaderboard_strip_prefix(isolated_test_db):
    uid_iso = 887001
    await cdb.update_user_settings_db(uid_iso, "b", is_isolated=1)
    await isolated_test_db.execute("UPDATE Users SET balance = 50000 WHERE user_id = ? AND board_id = 'b'", (uid_iso,))
    await isolated_test_db.commit()

    # leaderboard_card text & fetch strip custom_prefix and mask isolated
    entry = leaderboard_card.LeaderboardEntry(
        user_id=uid_iso, rank=1, anon_tag="Анон", custom_prefix="SECRET_PREFIX", value=50000, is_caller=False,
    )
    ld = leaderboard_card.LeaderboardData(
        board_id="b", mode="balance", mode_title="ТОП", unit="RUB",
        entries=[entry], caller_id=0, caller_rank=0, caller_value=0, total_users=1, total_metric=50000,
    )
    txt = leaderboard_card.format_leaderboard_text(ld)
    assert "SECRET_PREFIX" not in txt
    img_buf = leaderboard_card.draw_leaderboard_card(ld)
    assert img_buf.getbuffer().nbytes > 100

    # daily_digest masks isolated
    stats = daily_digest.DailyReactionStats(
        digest_date="2026-12-31", start_ts=0.0, end_ts=86400.0,
        based_op_id=uid_iso, based_op_reactions=10,
        clown_id=uid_iso, clown_reactions=5, sacred_pasta_post_num=100,
        sacred_pasta_author_id=uid_iso, sacred_pasta_reactions=7, sacred_pasta_snippet="pasta",
    )
    card = daily_digest.format_daily_digest_card(stats, stream="ru", isolated_user_ids={uid_iso})
    from common.anon_identity import get_anon_id
    assert get_anon_id(uid_iso, "ru") not in card

    # news_channel_publisher masks isolated
    fake_bot = MagicMock()
    fake_bot.get_me = AsyncMock(return_value=SimpleNamespace(username="tgach_bot"))
    with patch("news_channel_publisher.get_target_channels", return_value=(-100123, -100456)), \
         patch("news_channel_publisher.send_channel_content", AsyncMock(return_value=1)) as mock_send:
        await news_channel_publisher.publish_casino_jackpot_news(fake_bot, uid_iso, "slots", 1000, 500_000, 500.0)
        await news_channel_publisher.publish_oligarch_raid_news(fake_bot, uid_iso, 100_000, 500_000, 400_000)
        await news_channel_publisher.publish_whale_safe_rare_drop(fake_bot, uid_iso, "Tier", "Trophy", 70_000)
        await news_channel_publisher.publish_post_numeral_milestone(fake_bot, "b", 777777, {"label": "гет"}, {"type": "text", "text": "x"}, uid_iso)
    for c in mock_send.call_args_list:
        assert get_anon_id(uid_iso) not in c.kwargs["header_text"]
        assert get_anon_id(uid_iso) not in c.kwargs["body_text"]

    # Wave 13 intentionally restored synthetic [tag] on _format_thread_mirror;
    # _format_opushchenie and _format_punitive_deanon omit [tag] next to fake op_id.
    mirror_line = abu_engine._format_thread_mirror("hello").split("\n")[2]
    assert "[" in mirror_line and "]" in mirror_line
    assert "[" not in abu_engine._format_opushchenie("hello").split("\n")[2]
    assert "[" not in abu_engine._format_punitive_deanon("hello").split("\n")[2]


def test_help_text_and_user_manager_togglegif_removed():
    for lang in ("ru", "en", "jp"):
        assert "/togglegif" not in help_text.get_help_hub_page("settings", lang=lang)
        assert "/togglegif" not in help_text.get_help_hub_page("all", lang=lang)
    import inspect
    src = inspect.getsource(user_manager.process_help_menu)
    assert "/togglegif" not in src


def test_site_media_bans_skip_upload_before_bot_pool(isolated_test_db):
    from fastapi_cache import FastAPICache
    from fastapi_cache.backends.inmemory import InMemoryBackend
    FastAPICache.init(InMemoryBackend())
    client = TestClient(site_main.app, raise_server_exceptions=False)
    site_main.app.state.file_uploader_bot = MagicMock()

    with patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="US")), \
         patch("site_tgach.main.get_system_setting", AsyncMock(return_value="false")), \
         patch("site_tgach.main.verify_pow", return_value=True), \
         patch("site_tgach.main.get_user_status", AsyncMock(return_value=None)), \
         patch("site_tgach.main.get_shadow_mute_status", AsyncMock(return_value=False)), \
         patch("site_tgach.main.get_user_media_bans", AsyncMock(return_value={"shadow_ban_media": True, "shadow_ban_gif": False, "shadow_ban_sticker": False, "lie_media": False})), \
         patch("site_tgach.main.upload_with_bot_pool", AsyncMock()) as mock_up:
        res = client.post(
            "/api/post/b",
            data={"post_mode": "new_thread", "text": "shadow media test"},
            files={"images": ("cat.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 32, "image/jpeg")},
        )
    assert res.status_code == 200
    mock_up.assert_not_awaited()
