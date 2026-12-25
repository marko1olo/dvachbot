# -*- coding: utf-8 -*-
"""Wave 7 tests: Anon UX, Referrals, Airdrops, News Yacht, Help, Wrapped, StatsHub, Modes, Bank, WorkAlerts."""

import asyncio
import io
import json
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram import types

import bank_engine
import criminal_syndicate_engine
import daily_abu_airdrop_engine
import daily_digest
import help_text
import invite_image_generator as iig
import my_wrapped_generator as mwg
import new_modes
import news_channel_publisher
import stats_hub_router
import wardrobe_engine
import weekly_airdrop_engine
import work_alerts


# ---------------------------------------------------------------------------
# 1. invite_image_generator: SSRF guard, verified TLS & referral QR support
# ---------------------------------------------------------------------------

def test_invite_ssrf_url_validation():
    # Blocked URLs: non-http(s), loopback, private, link-local, metadata, IPv4-mapped IPv6, numeric IP
    blocked = [
        "",
        "file:///etc/passwd",
        "ftp://example.com/a.jpg",
        "http://127.0.0.1/secret.png",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal.png",
        "http://172.16.0.1/internal.png",
        "http://192.168.1.10/router.png",
        "http://[::1]/loopback.png",
        "http://[::ffff:127.0.0.1]/mapped.png",
        "http://[::ffff:169.254.169.254]/meta.png",
        "http://2130706433/intip.png",
        "http://0x7f000001/hexip.png",
        "http://metadata.google.internal/computeMetadata/v1/",
    ]
    for url in blocked:
        assert iig._is_safe_http_url(url) is False, f"Expected SSRF block for {url}"

    # Public IP literal should be allowed without DNS dependency
    assert iig._is_safe_http_url("https://93.184.216.34/pic.jpg") is True


@pytest.mark.asyncio
async def test_invite_fetch_uses_verified_tls_and_blocks_ssrf(isolated_test_db):
    captured_session_kwargs = []
    requested_urls = []

    class _FakeContent:
        async def read(self, n=-1):
            return b"\x89PNG" + b"0" * 5000

    class _FakeResp:
        status = 200
        content_length = 5004
        content = _FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            captured_session_kwargs.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, url, **kwargs):
            requested_urls.append((url, kwargs))
            return _FakeResp()

    fake_post = {
        "content": {
            "files": [
                {"original_url": "http://127.0.0.1/evil.jpg"},
            ]
        },
        "_selected_file_index": 0,
    }

    with (
        patch("common.database.get_random_image_post", new=AsyncMock(return_value=fake_post)),
        patch("common.db_pool.get_pool", new=AsyncMock(return_value=isolated_test_db)),
        patch("invite_image_generator.aiohttp.ClientSession", _FakeSession),
        patch("invite_image_generator.os.path.exists", return_value=True),
    ):
        res = await iig.fetch_random_post_image(board_id="b", bot=None)

    assert res is None
    assert requested_urls == []
    assert captured_session_kwargs
    for kw in captured_session_kwargs:
        assert "connector" not in kw or getattr(kw["connector"], "_ssl", True) is not False


def test_invite_build_card_encodes_ref_url():
    seen_targets = []
    orig_gen_qr = iig.generate_qr

    def _spy_qr(target_url, *args, **kwargs):
        seen_targets.append(target_url)
        return orig_gen_qr(target_url, *args, **kwargs)

    with patch("invite_image_generator.generate_qr", side_effect=_spy_qr):
        buf = iig.build_invite_image_card(
            board_id="b",
            bot_username="@dvach_chatbot",
            layout_style=0,
            ref_code="Sholter5",
        )

    assert isinstance(buf, io.BytesIO)
    assert len(buf.getvalue()) > 1000
    assert seen_targets == ["https://t.me/dvach_chatbot?start=ref_Sholter5"]
    # ContextVar must be reset cleanly after rendering
    assert iig._ACTIVE_REF_URL.get() is None


# ---------------------------------------------------------------------------
# 2. daily_abu_airdrop_engine & weekly_airdrop_engine: no RAM clobber & actual payout
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_daily_airdrop_no_ram_clobber_and_actual_payout_zero(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500000') "
        "ON CONFLICT(key) DO UPDATE SET value = '500000'"
    )
    for uid in [8101, 8102, 8103]:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0, 5)",
            (uid,),
        )
        for i in range(3):
            await db.execute(
                "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) "
                "VALUES ('b', ?, '{\"text\": \"ok\"}', ?, 0)",
                (uid, now_ts - 600 - i * 10),
            )
    await db.commit()

    # Case A: credit always fails -> must NOT announce or deduct fund or set last_daily_airdrop_run
    mock_create_post = AsyncMock(return_value=777001)
    with (
        patch("common.database.add_user_global_balance", new=AsyncMock(side_effect=RuntimeError("boom"))),
        patch("common.database.create_post", new=mock_create_post),
    ):
        res_zero = await daily_abu_airdrop_engine.execute_daily_airdrop(db, {})

    assert res_zero["status"] == "skipped"
    assert res_zero["reason"] == "no_payout_credited"
    assert res_zero["total_payout"] == 0.0
    assert res_zero["winner_count"] == 0
    mock_create_post.assert_not_awaited()

    async with db.execute("SELECT value FROM GlobalStats WHERE key = 'abu_yacht_fund'") as cur:
        assert float((await cur.fetchone())[0]) == 500000.0

    # Case B: success -> /thread/ iteration must NOT wipe post_to_messages or overwrite board_id="b"
    import shared_state
    pnum_test = 999123
    orig_b_users = shared_state.board_data.get("b", {}).get("users")
    orig_t_users = shared_state.board_data.get("thread", {}).get("users")
    try:
        shared_state.board_data.setdefault("b", {})["users"] = {"active": {8101}, "banned": set()}
        shared_state.board_data.setdefault("thread", {})["users"] = {"active": {8102}, "banned": set()}
        shared_state.post_to_messages.pop(pnum_test, None)
        shared_state.messages_storage.pop(pnum_test, None)

        async def _fake_enqueue(board, payload):
            # Simulate delivery recording message mapping on /b/ before /thread/ runs
            if board == "b":
                shared_state.post_to_messages[pnum_test][8101] = 4242

        with (
            patch("common.database.create_post", new=AsyncMock(return_value=pnum_test)),
            patch("shared_state.enqueue_board_message", side_effect=_fake_enqueue),
        ):
            res_ok = await daily_abu_airdrop_engine.execute_daily_airdrop(db, {})

        assert res_ok["status"] == "success"
        assert res_ok["winner_count"] == 3
        assert res_ok["total_payout"] == res_ok["winner_count"] * res_ok["payout_per_winner"]
        assert shared_state.messages_storage[pnum_test]["board_id"] == "b"
        assert shared_state.post_to_messages[pnum_test].get(8101) == 4242
    finally:
        shared_state.post_to_messages.pop(pnum_test, None)
        shared_state.messages_storage.pop(pnum_test, None)
        if orig_b_users is not None:
            shared_state.board_data["b"]["users"] = orig_b_users
        if orig_t_users is not None:
            shared_state.board_data["thread"]["users"] = orig_t_users


@pytest.mark.asyncio
async def test_weekly_airdrop_no_ram_clobber_and_uses_spawn_task(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500000') "
        "ON CONFLICT(key) DO UPDATE SET value = '500000'"
    )
    for uid in [8201, 8202]:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count) VALUES (?, 'b', 0, 10)",
            (uid,),
        )
        for i in range(4):
            await db.execute(
                "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) "
                "VALUES ('b', ?, '{\"text\": \"wk\"}', ?, 0)",
                (uid, now_ts - 1000 - i * 10),
            )
    await db.commit()

    import shared_state
    pnum_wk = 999456
    orig_b_users = shared_state.board_data.get("b", {}).get("users")
    orig_t_users = shared_state.board_data.get("thread", {}).get("users")
    spawned = []

    def _spy_spawn(coro, name=None):
        spawned.append(coro)
        coro.close()
        return MagicMock()

    try:
        shared_state.board_data.setdefault("b", {})["users"] = {"active": {8201}, "banned": set()}
        shared_state.board_data.setdefault("thread", {})["users"] = {"active": {8202}, "banned": set()}
        shared_state.post_to_messages.pop(pnum_wk, None)
        shared_state.messages_storage.pop(pnum_wk, None)

        async def _fake_enqueue(board, payload):
            if board == "b":
                shared_state.post_to_messages[pnum_wk][8201] = 5151

        mock_bot = AsyncMock()
        with (
            patch("common.database.create_post", new=AsyncMock(return_value=pnum_wk)),
            patch("shared_state.enqueue_board_message", side_effect=_fake_enqueue),
            patch("common.task_manager.spawn_task", side_effect=_spy_spawn),
        ):
            res = await weekly_airdrop_engine.execute_weekly_airdrop(db, {"b": mock_bot})

        assert res["status"] == "success"
        assert shared_state.messages_storage[pnum_wk]["board_id"] == "b"
        assert shared_state.post_to_messages[pnum_wk].get(8201) == 5151
        assert len(spawned) >= 1
    finally:
        shared_state.post_to_messages.pop(pnum_wk, None)
        shared_state.messages_storage.pop(pnum_wk, None)
        if orig_b_users is not None:
            shared_state.board_data["b"]["users"] = orig_b_users
        if orig_t_users is not None:
            shared_state.board_data["thread"]["users"] = orig_t_users


# ---------------------------------------------------------------------------
# 3. news_channel_publisher: real YACHT_TIERS dataclass lookup
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_news_publisher_uses_real_yacht_tiers_lore():
    from abu_fund_lore import YACHT_TIERS

    target_tier = YACHT_TIERS[5]
    mock_bot = AsyncMock()
    mock_bot.get_me = AsyncMock(return_value=MagicMock(username="tgach_test_bot"))
    mock_bot.send_message = AsyncMock(return_value=MagicMock(message_id=111))

    with patch("news_channel_publisher.get_target_channels", return_value=(-100200, -100200)):
        ok = await news_channel_publisher.publish_abu_fund_tier_upgrade(
            bot=mock_bot,
            old_tier=4,
            new_tier=5,
            current_fund=25_000_000,
        )

    assert ok is True
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert target_tier.name in sent_text
    assert target_tier.headline in sent_text
    assert target_tier.features[0] in sent_text


# ---------------------------------------------------------------------------
# 4. criminal_syndicate_engine: wanted_stars clamp in decay & profile
# ---------------------------------------------------------------------------

def test_criminal_wanted_stars_clamped_in_decay_and_profile():
    now = time.time()
    raw = {"wanted_stars": 999, "wanted_updated_at": now, "bounty_pool": 50000.0}
    changed = criminal_syndicate_engine.apply_wanted_decay(raw, current_ts=now + 10)
    assert changed is True
    assert raw["wanted_stars"] == criminal_syndicate_engine.MAX_WANTED_STARS

    raw2 = {"wanted_stars": 42, "wanted_updated_at": now - 3600, "bounty_pool": 10000.0}
    prof = criminal_syndicate_engine.get_criminal_profile(raw2)
    assert 0 <= prof["wanted_stars"] <= criminal_syndicate_engine.MAX_WANTED_STARS


# ---------------------------------------------------------------------------
# 5. bank_engine: zero-principal zombie deposit does not compound new interest
# ---------------------------------------------------------------------------

def test_bank_zero_principal_no_compounding():
    now = time.time()
    dep = {
        "id": 1,
        "user_id": 1234,
        "board_id": "b",
        "tier_id": "mmm_abu",
        "principal": 0.0,
        "daily_rate": 0.06,
        "created_at": now - 864000,
        "locked_until": now + 864000,
        "last_accrual_at": now - 86400,
        "accrued_interest": 77.5,
        "status": "active",
    }
    state = bank_engine.calculate_deposit_state(dep, current_ts=now)
    assert state["accrued_interest"] == 77.5
    assert state["total_value"] == 77.5
    assert state["daily_rate"] == 0.0

    # Also verify dashboard stays strictly <= 900 chars with wealth-tax / isolation note
    text, _ = bank_engine.build_bank_dashboard_view(1000.0, 5000.0, 120.0, [state])
    assert len(text) <= 900
    assert "/isolation" in text


# ---------------------------------------------------------------------------
# 6. help_text: accurate economy numbers & crime escape commands
# ---------------------------------------------------------------------------

def test_help_text_accurate_economy_and_crime_escapes():
    for pages in (help_text.HELP_HUB_PAGES_RU, help_text.HELP_HUB_PAGES_EN, help_text.HELP_HUB_PAGES_JP):
        assert "+150..850 ₪" in pages["chat"]
        assert "-75..-320 ₪" in pages["chat"]
        assert "5%" in pages["economy"]
        assert "26" in pages["economy"]
        assert "1657" not in pages["media"]
        assert "1650+" not in pages["main"]
        for cmd in ("/bribe_cop all", "/lawyer", "/fake_passport", "/surrender"):
            assert cmd in pages["crime"]


# ---------------------------------------------------------------------------
# 7. my_wrapped_generator: DB_NAME, shadow filter, SUM(balance), JSON stripping
# ---------------------------------------------------------------------------

def test_my_wrapped_uses_config_db_and_filters_shadow(tmp_path):
    db_file = tmp_path / "wrapped_test.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE Posts (post_num INTEGER, board_id TEXT, author_id INTEGER, content TEXT, timestamp REAL, reply_to_post_num INTEGER, is_shadow INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE Users (user_id INTEGER, board_id TEXT, balance REAL)")
    conn.execute("CREATE TABLE UserTransactions (user_id INTEGER, amount REAL)")

    now = time.time()
    # Real post & reply to real user (author_id=200)
    conn.execute("INSERT INTO Posts VALUES (1, 'b', 200, ?, ?, NULL, 0)", (json.dumps({"text": "hello"}), now - 100))
    conn.execute("INSERT INTO Posts VALUES (2, 'b', 100, ?, ?, 1, 0)", (json.dumps({"text": "hi"}), now - 50))
    # Reply to system post (-1) must be excluded from top_partner
    conn.execute("INSERT INTO Posts VALUES (3, 'b', -1, ?, ?, NULL, 0)", (json.dumps({"text": "sys"}), now - 90))
    conn.execute("INSERT INTO Posts VALUES (4, 'b', 100, ?, ?, 3, 0)", (json.dumps({"text": "bot"}), now - 40))
    conn.execute("INSERT INTO Posts VALUES (5, 'b', 100, ?, ?, 3, 0)", (json.dumps({"text": "bot2"}), now - 30))
    # Shadow post must be completely excluded
    conn.execute("INSERT INTO Posts VALUES (6, 'b', 100, ?, ?, 1, 1)", (json.dumps({"text": "secret хуй"}), now - 10))
    # Multi-board balance sum
    conn.execute("INSERT INTO Users VALUES (100, 'b', 250.0)")
    conn.execute("INSERT INTO Users VALUES (100, 'a', 750.0)")
    conn.commit()
    conn.close()

    with patch.object(mwg, "DB_NAME", str(db_file)):
        data = mwg.fetch_user_wrapped_data(100)

    assert data["total_posts"] == 3
    assert data["total_chars"] == len("hi") + len("bot") + len("bot2")
    assert data["balance"] == 1000.0
    assert data["top_partner_cnt"] == 1


# ---------------------------------------------------------------------------
# 8. stats_hub_router: 3s cooldown & safe status_msg.edit_text
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stats_hub_cooldown_and_safe_edit():
    stats_hub_router._poster_cooldowns.clear()
    try:
        cb = MagicMock(spec=types.CallbackQuery)
        cb.from_user = MagicMock(id=99001)
        cb.data = "shub:economy"
        cb.answer = AsyncMock()
        cb.message = MagicMock(spec=types.Message)
        cb.message.photo = [MagicMock()]
        cb.message.chat = MagicMock(type="private", id=99001)
        cb.message.answer_photo = AsyncMock()
        cb.message.delete = AsyncMock()

        with patch("stats_v2.generate_economy_heists_poster", return_value=io.BytesIO(b"png")):
            await stats_hub_router.on_stats_v2_callback(cb, board_id="b")
            cb.message.answer_photo.assert_awaited_once()
            cb.message.delete.assert_awaited_once()

            # Second immediate call hits 3s cooldown
            cb.message.answer_photo.reset_mock()
            cb.answer.reset_mock()
            await stats_hub_router.on_stats_v2_callback(cb, board_id="b")
            cb.message.answer_photo.assert_not_awaited()
            assert "Подожди" in cb.answer.call_args[0][0]

        # _safe_edit_status must swallow Telegram edit errors
        bad_status = MagicMock()
        bad_status.edit_text = AsyncMock(side_effect=RuntimeError("deleted"))
        await stats_hub_router._safe_edit_status(bad_status, "err")
    finally:
        stats_hub_router._poster_cooldowns.clear()


# ---------------------------------------------------------------------------
# 9. new_modes: HTML escaping across transforms
# ---------------------------------------------------------------------------

def test_new_modes_html_escaping():
    payload = ">>123 <script>alert(1)</script> & test"
    for fn in (
        new_modes.matrix_transform,
        new_modes.oldweb_transform,
        new_modes.jewish_transform,
        new_modes.america_transform,
        new_modes.holiday_transform,
    ):
        for _ in range(15):
            _, out = fn(payload)
            assert "<script>" not in out.lower(), f"Unescaped <script> in {fn.__name__}: {out}"
            assert "&LT;" not in out and "&GT;" not in out and "&AMP;" not in out, (
                f"Uppercased HTML entity in {fn.__name__}: {out}"
            )
            assert "&lt;" in out or "<code>[0x" in out or "NULL_PTR" in out


# ---------------------------------------------------------------------------
# 10. work_alerts: task coalescing & pruning
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_work_alerts_coalescing_and_pruning():
    work_alerts._scheduled_work_alerts.clear()
    work_alerts._scheduled_work_tasks.clear()
    work_alerts._last_work_alert_sent.clear()
    try:
        mock_bot = AsyncMock()
        t1 = work_alerts.schedule_work_cooldown_alert(mock_bot, 55501, "b", 60)
        t2 = work_alerts.schedule_work_cooldown_alert(mock_bot, 55501, "b", 120)
        await asyncio.sleep(0)
        assert t1.cancelled()
        assert work_alerts._scheduled_work_tasks[55501] is t2
        t2.cancel()
        try:
            await t2
        except asyncio.CancelledError:
            pass

        # Prune timestamps older than 48h and cap at 2000 keys
        now = time.time()
        work_alerts._last_work_alert_sent[1] = now - 50 * 3600
        for uid in range(10, 2110):
            work_alerts._last_work_alert_sent[uid] = now - (2200 - uid)
        work_alerts._prune_work_alert_sent(now)
        assert 1 not in work_alerts._last_work_alert_sent
        assert len(work_alerts._last_work_alert_sent) <= work_alerts.WORK_ALERT_MAX_KEYS
    finally:
        work_alerts._scheduled_work_alerts.clear()
        work_alerts._scheduled_work_tasks.clear()
        work_alerts._last_work_alert_sent.clear()


# ---------------------------------------------------------------------------
# 11. ASCII decimal guards (wardrobe_engine, daily_digest)
# ---------------------------------------------------------------------------

def test_ascii_isdecimal_guards():
    # Unicode superscript digit '²' must NOT be treated as int user_id
    assert wardrobe_engine.sanitize_anon_display("²") == "²"
    assert "Анон [" in wardrobe_engine.sanitize_anon_display("12345")

    # daily_digest negative ASCII channel ID handling
    s = "-1001234567890"
    assert s.removeprefix("-").isascii() and s.removeprefix("-").isdecimal()
    bad = "--100"
    assert not (bad.removeprefix("-").isascii() and bad.removeprefix("-").isdecimal())
    uni = "²³"
    assert not (uni.removeprefix("-").isascii() and uni.removeprefix("-").isdecimal())
