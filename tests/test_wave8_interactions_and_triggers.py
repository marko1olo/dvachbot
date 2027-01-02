# -*- coding: utf-8 -*-
"""Wave 8 tests: PvP/economy interaction triggers, push inline actions, and site loopback trap guard."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.exceptions import HTTPException

import auction_engine
import common.database
import criminal_syndicate_engine
import daily_abu_airdrop_engine
import dice_duel_engine
import event_push_engine
import market_engine
import russian_roulette_pvp
import ttt_engine
import whale_economy_engine
from site_tgach.main import BOT_VIOLATIONS, IP_TROLL_CONFIG, custom_404_handler


def _make_request(path: str, client_ip: str, user_agent: str = "curl/8.0"):
    return SimpleNamespace(
        url=SimpleNamespace(path=path),
        client=SimpleNamespace(host=client_ip),
        headers={"user-agent": user_agent},
        method="GET",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("loopback_ip", ["127.0.0.1", "::1", "localhost"])
async def test_loopback_not_trapped_on_archive_zip(loopback_ip):
    """Loopback probes on scanner paths return 404 without poisoning IP_TROLL_CONFIG / BOT_VIOLATIONS."""
    IP_TROLL_CONFIG.pop(loopback_ip, None)
    BOT_VIOLATIONS.pop(loopback_ip, None)

    req = _make_request("/archive.zip", client_ip=loopback_ip)
    with patch("site_tgach.main.honey_pot_troll", new_callable=AsyncMock) as mock_troll:
        resp = await custom_404_handler(req, HTTPException(status_code=404))
        assert resp.status_code == 404
        mock_troll.assert_not_awaited()
        assert loopback_ip not in IP_TROLL_CONFIG
        assert BOT_VIOLATIONS.get(loopback_ip, 0) == 0


@pytest.mark.asyncio
async def test_external_ip_still_trapped_on_archive_zip():
    """Non-loopback scanner requests continue to trigger AUTO-TRAP."""
    attacker_ip = "198.51.100.77"
    IP_TROLL_CONFIG.pop(attacker_ip, None)
    BOT_VIOLATIONS.pop(attacker_ip, None)

    req = _make_request("/archive.zip", client_ip=attacker_ip, user_agent="Masscan/1.0")
    with patch("site_tgach.main.honey_pot_troll", new_callable=AsyncMock) as mock_troll:
        mock_troll.return_value = SimpleNamespace(status_code=200)
        await custom_404_handler(req, HTTPException(status_code=404))
        mock_troll.assert_awaited_once()
        assert attacker_ip in IP_TROLL_CONFIG
        assert BOT_VIOLATIONS[attacker_ip] >= 1


@pytest.mark.asyncio
async def test_push_duel_open_receives_reply_markup_and_start_payload(isolated_test_db):
    """main._handle_duel_create passes inline Accept reply_markup and start_payload to push_duel_open."""
    import main

    db = isolated_test_db
    user_id = 81001
    await common.database.add_user_global_balance(db, user_id, "b", 5000.0)
    await db.commit()

    sent_msg = SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=501)
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=user_id)
    msg.chat = SimpleNamespace(id=user_id, type="private")
    msg.text = "/duel 500"
    msg.caption = None
    msg.reply_to_message = None
    msg.bot = AsyncMock()
    msg.answer = AsyncMock(return_value=sent_msg)
    msg.delete = AsyncMock()

    spawned = []

    def _capture_spawn(coro, *args, **kwargs):
        spawned.append((kwargs.get("name"), coro))
        coro.close()
        return None

    mock_push = AsyncMock(return_value=1)
    with (
        patch("main.get_pool", return_value=db),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("main.spawn_task", side_effect=_capture_spawn),
        patch("event_push_engine.push_duel_open", new=mock_push),
    ):
        await main._handle_duel_create(msg, "b", ["500"], stream="ru")

    async with main.classic_duel_lock:
        main._active_duels.pop(user_id, None)

    mock_push.assert_called_once()
    kwargs = mock_push.call_args.kwargs
    assert "reply_markup" in kwargs and kwargs["reply_markup"] is not None
    cb_data = kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert cb_data.startswith("duel_accept:")
    assert kwargs["start_payload"].startswith("duel_")


@pytest.mark.asyncio
async def test_push_rr_open_receives_reply_markup_and_start_payload(isolated_test_db):
    """russian_roulette_pvp.cmd_russian_roulette passes inline Accept reply_markup and start_payload."""
    db = isolated_test_db
    user_id = 81002
    await common.database.add_user_global_balance(db, user_id, "b", 5000.0)
    await db.commit()

    sent_msg = SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=601)
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=user_id)
    msg.chat = SimpleNamespace(id=user_id, type="private")
    msg.text = "/rr 500"
    msg.caption = None
    msg.reply_to_message = None
    msg.bot = AsyncMock()
    msg.answer = AsyncMock(return_value=sent_msg)

    mock_push = AsyncMock(return_value=1)

    def _capture_spawn(coro, *args, **kwargs):
        coro.close()
        return None

    with (
        patch("russian_roulette_pvp.get_pool", return_value=db),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("banner_manager.send_banner_message", new=AsyncMock(return_value=sent_msg)),
        patch("russian_roulette_pvp.spawn_task", side_effect=_capture_spawn),
        patch("event_push_engine.push_rr_open", new=mock_push),
    ):
        await russian_roulette_pvp.cmd_russian_roulette(msg, board_id="b", stream="ru")

    russian_roulette_pvp.active_rr_games.clear()

    mock_push.assert_called_once()
    kwargs = mock_push.call_args.kwargs
    assert "reply_markup" in kwargs and kwargs["reply_markup"] is not None
    cb_data = kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert cb_data.startswith("rr_accept:")
    assert kwargs["start_payload"].startswith("rr_")


@pytest.mark.asyncio
async def test_push_raid_oligarch_and_eligibility_threshold(isolated_test_db):
    """auction_engine uses <25k threshold, 3-crew on small boards, and passes reply_markup + start_payload."""
    db = isolated_test_db
    initiator = 81010
    oligarch = 81099
    # 12,000 ₪ qualifies under <25,000 ₪ threshold; 25,000 ₪ is rejected
    await common.database.add_user_global_balance(db, initiator, "b", 12000.0)
    await db.execute("UPDATE Users SET posts_count = 30 WHERE user_id = ?", (initiator,))
    await common.database.add_user_global_balance(db, oligarch, "b", 25000.0)
    await db.execute("UPDATE Users SET posts_count = 30 WHERE user_id = ?", (oligarch,))
    await db.commit()

    ok_12k, _ = await auction_engine.check_raid_proletarian(db, initiator)
    ok_25k, reason_25k = await auction_engine.check_raid_proletarian(db, oligarch)
    assert ok_12k is True
    assert ok_25k is False
    assert "25,000 ₪" in reason_25k

    # Only 1 eligible active user (<15) => crew requirement drops cleanly to 3
    assert await auction_engine.get_required_raid_crew(db, "b") == 3

    auction_engine._ACTIVE_RAIDS.clear()
    msg = AsyncMock()
    msg.from_user = SimpleNamespace(id=initiator)
    msg.chat = SimpleNamespace(id=777)
    msg.text = f"/raid_oligarch {oligarch}"
    msg.board_id = "b"
    msg.reply_to_message = None
    msg.bot = AsyncMock()
    msg.reply = AsyncMock()

    mock_push = AsyncMock(return_value=1)

    def _capture_spawn(coro, *args, **kwargs):
        coro.close()
        return None

    with (
        patch("auction_engine.get_pool", return_value=db),
        patch("common.database.is_shadow_muted", new=AsyncMock(return_value=False)),
        patch("common.bot_helpers.check_user_is_muted", new=AsyncMock(return_value=False)),
        patch("auction_engine.spawn_task", side_effect=_capture_spawn),
        patch("event_push_engine.push_raid_oligarch", new=mock_push),
    ):
        await auction_engine.cmd_raid_oligarch(msg, board_id="b")

    assert len(auction_engine._ACTIVE_RAIDS) == 1
    raid = next(iter(auction_engine._ACTIVE_RAIDS.values()))
    assert raid["required_crew"] == 3

    mock_push.assert_called_once()
    kwargs = mock_push.call_args.kwargs
    assert "reply_markup" in kwargs and kwargs["reply_markup"] is not None
    cb_data = kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert cb_data.startswith("raid_join_")
    assert kwargs["start_payload"].startswith("raid_")

    # With >=15 eligible 7d-active users, crew requirement returns to 5
    now_ts = time.time()
    for uid in range(81100, 81115):
        await common.database.add_user_global_balance(db, uid, "b", 100.0)
        await db.execute("UPDATE Users SET posts_count = 30 WHERE user_id = ?", (uid,))
        await db.execute(
            "INSERT INTO Posts (board_id, author_id, content, timestamp) VALUES ('b', ?, '{}', ?)",
            (uid, now_ts - 60.0),
        )
    await db.commit()
    assert await auction_engine.get_required_raid_crew(db, "b") == 5
    auction_engine._ACTIVE_RAIDS.clear()


@pytest.mark.asyncio
async def test_dice_and_ttt_open_push_with_accept_button():
    """Open Dice and TTT challenges schedule throttled pushes carrying Accept inline buttons."""
    dice_duel_engine._dice_open_push_ts.clear()
    ttt_engine._ttt_open_push_ts.clear()
    mock_bot = AsyncMock()
    mock_push = AsyncMock(return_value=1)

    def _capture_spawn(coro, *args, **kwargs):
        coro.close()
        return None

    dice_kb = dice_duel_engine.get_dice_challenge_keyboard("dg1")
    with (
        patch.object(event_push_engine, "push_event_to_board", new=mock_push),
        patch("dice_duel_engine.spawn_task", side_effect=_capture_spawn),
    ):
        dice_duel_engine._spawn_dice_open_push(mock_bot, "b", 55501, "dg1", 500, 2, dice_kb)
        dice_duel_engine._spawn_dice_open_push(mock_bot, "b", 55501, "dg2", 500, 2, dice_kb)

    assert mock_push.call_count == 1
    assert mock_push.call_args.kwargs["event_type"] == "dice_open"
    assert mock_push.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "dice_accept:dg1"

    mock_push.reset_mock()
    ttt_kb = ttt_engine.get_ttt_challenge_keyboard("tg1")
    with (
        patch.object(event_push_engine, "push_event_to_board", new=mock_push),
        patch("ttt_engine.spawn_task", side_effect=_capture_spawn),
    ):
        ttt_engine._spawn_ttt_open_push(mock_bot, "b", 55502, "tg1", 700, ttt_kb)
        ttt_engine._spawn_ttt_open_push(mock_bot, "b", 55502, "tg2", 700, ttt_kb)

    assert mock_push.call_count == 1
    assert mock_push.call_args.kwargs["event_type"] == "ttt_open"
    assert mock_push.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "ttt:join:tg1"


@pytest.mark.asyncio
async def test_wanted_poster_broadcast_threshold_throttle_and_anonymity():
    """Wanted poster broadcasts only at >=2★ or >=10k bounty, throttles 6h/user, hides raw user_id."""
    criminal_syndicate_engine._wanted_broadcast_cooldowns.clear()
    raw_uid = 987654321
    mock_bot = MagicMock()
    mock_post = AsyncMock(return_value=123)

    with patch("post_processor.process_new_post", new=mock_post):
        # Below threshold: skipped
        ok_low = await criminal_syndicate_engine.maybe_broadcast_wanted_poster(
            mock_bot, "b", raw_uid, stars=1, bounty=5000.0, now_ts=1000.0
        )
        assert ok_low is False
        assert mock_post.await_count == 0

        # At 2★ threshold: posted anonymously
        ok_2star = await criminal_syndicate_engine.maybe_broadcast_wanted_poster(
            mock_bot, "b", raw_uid, stars=2, bounty=10000.0, now_ts=1000.0
        )
        assert ok_2star is True
        assert mock_post.await_count == 1
        params = mock_post.call_args[0][0]
        text = params.content["text"]
        assert "WANTED" in text
        assert "2★" in text
        assert "10,000 ₪" in text
        assert "/arrest" in text
        assert str(raw_uid) not in text

        # Within 6h cooldown: throttled
        ok_dup = await criminal_syndicate_engine.maybe_broadcast_wanted_poster(
            mock_bot, "b", raw_uid, stars=3, bounty=15000.0, now_ts=1000.0 + 3600.0
        )
        assert ok_dup is False
        assert mock_post.await_count == 1

        # After 6h cooldown: allowed again
        ok_after = await criminal_syndicate_engine.maybe_broadcast_wanted_poster(
            mock_bot, "b", raw_uid, stars=3, bounty=15000.0, now_ts=1000.0 + 6 * 3600.0 + 1.0
        )
        assert ok_after is True
        assert mock_post.await_count == 2


@pytest.mark.asyncio
async def test_market_listing_announcement_throttled_and_escaped():
    """Market listing announcement is 1 line, HTML-escaped, and throttled globally for 10m."""
    market_engine._last_market_listing_announce_ts = 0.0
    mock_bot = MagicMock()
    mock_post = AsyncMock(return_value=456)

    with patch("post_processor.process_new_post", new=mock_post):
        ok1 = await market_engine.maybe_announce_market_listing(
            mock_bot, "b", "<b>Заточка</b>", 1500.0, now_ts=2000.0
        )
        ok2 = await market_engine.maybe_announce_market_listing(
            mock_bot, "b", "Броник", 2500.0, now_ts=2000.0 + 120.0
        )
        ok3 = await market_engine.maybe_announce_market_listing(
            mock_bot, "b", "Броник", 2500.0, now_ts=2000.0 + 601.0
        )

    assert ok1 is True
    assert ok2 is False
    assert ok3 is True
    assert mock_post.await_count == 2
    first_text = mock_post.call_args_list[0][0][0].content["text"]
    assert "\n" not in first_text
    assert "&lt;b&gt;Заточка&lt;/b&gt;" in first_text
    assert "1,500 ₪" in first_text
    assert "/market" in first_text


@pytest.mark.asyncio
async def test_daily_housekeeping_expires_market_seeds_auction_and_footer(isolated_test_db):
    """Daily housekeeping expires stale market lots, seeds 1 auction when empty, and renders footer."""
    db = isolated_test_db
    await market_engine.ensure_market_schema(db)
    await whale_economy_engine.ensure_auction_schema(db)

    seller_id = 82001
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, active_items) VALUES (?, 'b', 1000, 10, ?)",
        (seller_id, json.dumps({"wanted_stars": 2, "bounty_pool": 10000.0})),
    )
    stale_ts = time.time() - 40 * 86400.0
    await db.execute(
        """
        INSERT INTO MarketListings (seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at)
        VALUES (?, 'b', 'item_stale', 'misc', 'Старый лом', '{}', 500.0, 'active', ?)
        """,
        (seller_id, stale_ts),
    )
    # Fresh active lot that must stay active
    await db.execute(
        """
        INSERT INTO MarketListings (seller_id, seller_board_id, item_id, item_type, item_name, item_data, price, status, created_at)
        VALUES (?, 'b', 'item_fresh', 'misc', 'Свежий лот', '{}', 900.0, 'active', ?)
        """,
        (seller_id, time.time()),
    )
    await db.commit()

    mock_post = AsyncMock(return_value=789)
    with patch("post_processor.process_new_post", new=mock_post):
        hk1 = await daily_abu_airdrop_engine.run_daily_economy_housekeeping(db, bots={"b": MagicMock()})
        # Second call must NOT seed another auction since 1 is now active
        hk2 = await daily_abu_airdrop_engine.run_daily_economy_housekeeping(db, bots={"b": MagicMock()})

    assert hk1["expired_market"]["processed"] == 1
    assert hk1["seeded_auction_id"] is not None
    assert hk2["seeded_auction_id"] is None

    active_auctions = await whale_economy_engine.get_active_auctions(db)
    assert len(active_auctions) == 1
    assert 1_800.0 <= float(active_auctions[0]["start_price"]) <= 5_000.0
    mock_post.assert_awaited_once()

    summary = await daily_abu_airdrop_engine.fetch_daily_activity_summary(db)
    assert summary["active_auctions"] == 1
    assert summary["active_market_lots"] == 1
    assert summary["wanted_count"] == 1
    assert summary["wanted_bounty_total"] == 10000.0

    announcement = daily_abu_airdrop_engine.format_daily_board_announcement(
        winners=[seller_id],
        pool_size=5,
        payout=5000,
        activity_summary=summary,
    )
    assert "Сводка движа:" in announcement
    assert "Аукционы: <b>1</b>" in announcement
    assert "Базар: <b>1</b>" in announcement
    assert "Розыск: <b>1</b> (10,000 ₪)" in announcement
    assert "/court" in announcement and "/bet" in announcement and "/battle" in announcement and "/duel_rr" in announcement and "/auction" in announcement
