# -*- coding: utf-8 -*-
"""Regression tests for silent automated notifications (is_sage / disable_notification)
and anti-spam broadcast pacing across boards, DMs, and AI voice/spontaneous bursts.
"""

from __future__ import annotations

import asyncio
import datetime as real_dt
import io
import json
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

UTC = timezone.utc


def test_adjust_delay_for_msk_night():
    import shared_state

    # 12:00 UTC = 15:00 MSK; +3600s = 16:00 MSK -> unchanged
    noon_utc = datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC).timestamp()
    assert shared_state.adjust_delay_for_msk_night(3600.0, now_ts=noon_utc) == pytest.approx(3600.0)

    # 22:00 UTC = 01:00 MSK; +3600s = 02:00 MSK -> pushed by 7h to 09:00 MSK
    night_utc = datetime(2026, 12, 26, 22, 0, 0, tzinfo=UTC).timestamp()
    assert shared_state.adjust_delay_for_msk_night(3600.0, now_ts=night_utc) == pytest.approx(28800.0)


def test_cyberchad_coordinator_pacing_and_upfront_voice_reservation():
    from common import cyberchad_coordinator as cc

    cc.clear_coordinator_state()
    try:
        assert cc.SPONTANEOUS_BOARD_COOLDOWN_SEC == 900.0
        assert cc.SPONTANEOUS_QUIET_HOURS_COOLDOWN_SEC == 1800.0
        assert cc.SPONTANEOUS_MAX_PER_HOUR_PER_BOARD == 5
        assert cc.SPONTANEOUS_SAME_ANON_COOLDOWN_SEC == 480.0
        assert cc.VOICE_ROAST_BURST_MAX_PER_10M == 3

        t0 = 1_700_000_000.0
        assert cc.try_reserve_voice_roast("b", now=t0) is True
        assert cc.try_reserve_voice_roast("b", now=t0 + 1.0) is True
        assert cc.try_reserve_voice_roast("b", now=t0 + 2.0) is True
        assert cc.try_reserve_voice_roast("b", now=t0 + 3.0) is False
        # Isolated per board
        assert cc.try_reserve_voice_roast("sex", now=t0 + 3.0) is True
    finally:
        cc.clear_coordinator_state()


@pytest.mark.asyncio
async def test_concurrent_voice_roast_calls_do_not_bypass_burst_cap():
    import ai_manager
    from common.cyberchad_coordinator import clear_coordinator_state
    from common.tts_engine import CYBERCHAD_PRESETS

    clear_coordinator_state()
    ai_manager._ROAST_IN_FLIGHT.clear()
    ai_manager._LAST_USER_ROAST_TS.clear()

    async def _slow_llm(*args, **kwargs):
        await asyncio.sleep(0.03)
        return "Короткий разбор без воды."

    mock_http_client = AsyncMock()
    mock_http_client.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {"text": "Тестовая фраза длиннее пяти символов."},
    )

    def _make_msg(idx: int) -> MagicMock:
        m = MagicMock()
        m.content_type = "voice"
        m.voice = MagicMock(duration=8, file_id=f"conc_vf_{idx}", file_unique_id=f"conc_vfu_{idx}", file_size=400)
        m.video_note = None
        m.from_user = MagicMock(id=91000 + idx, is_bot=False)
        m.reply = AsyncMock()
        m.reply_voice = AsyncMock()
        return m

    bot = AsyncMock()
    bot.get_file.return_value = MagicMock(file_path="v.ogg", file_size=400)
    bot.download_file.side_effect = lambda *_a, **_kw: io.BytesIO(b"MOCK_VOICE_DATA_" * 8)

    try:
        with patch("ai_manager.httpx.AsyncClient") as mock_httpx_cls, \
             patch("ai_manager.summarize_text_with_hf", side_effect=_slow_llm) as mock_llm, \
             patch("common.tts_engine.synthesize_cyberchad_voice_with_meta", new_callable=AsyncMock, return_value=(b"OGG_OK", CYBERCHAD_PRESETS["classic"])), \
             patch("common.bot_helpers.process_new_post", new_callable=AsyncMock) as mock_proc, \
             patch("ai_manager.is_audio_silent_or_empty", new_callable=AsyncMock, return_value=False), \
             patch("common.token_pool.google_pool.get_all_active_tokens", return_value=[]), \
             patch("common.token_pool.groq_pool.get_all_active_tokens", return_value=["groq-key"]), \
             patch("summarize._load_google_keys", return_value=[]), \
             patch("common.database.get_pool", new_callable=AsyncMock):
            mock_httpx_cls.return_value.__aenter__.return_value = mock_http_client

            await asyncio.gather(
                ai_manager.transcribe_and_roast_voice_note(bot, _make_msg(1), board_id="b", stream="ru", post_num=501),
                ai_manager.transcribe_and_roast_voice_note(bot, _make_msg(2), board_id="b", stream="ru", post_num=502),
                ai_manager.transcribe_and_roast_voice_note(bot, _make_msg(3), board_id="b", stream="ru", post_num=503),
                ai_manager.transcribe_and_roast_voice_note(bot, _make_msg(4), board_id="b", stream="ru", post_num=504),
                ai_manager.transcribe_and_roast_voice_note(bot, _make_msg(5), board_id="b", stream="ru", post_num=505),
            )

        # Strict burst cap (3 per 10m) must block calls #4 and #5 even concurrently
        assert mock_llm.await_count == 3
        assert mock_proc.await_count == 6  # 3 roasts * (text + voice)
        for call in mock_proc.call_args_list:
            assert call.args[0].content.get("is_sage") is True
    finally:
        clear_coordinator_state()
        ai_manager._ROAST_IN_FLIGHT.clear()
        ai_manager._LAST_USER_ROAST_TS.clear()


@pytest.mark.asyncio
async def test_reaction_broadcast_engine_48h_and_disable_notification():
    import banner_manager
    import reaction_broadcast_engine as rbe

    assert rbe.DEFAULT_BROADCAST_INTERVAL_SECONDS == 172800

    bot = AsyncMock()
    bot.id = 77
    bot.send_photo = AsyncMock(return_value=MagicMock(message_id=10, photo=[]))
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=11))

    with patch.object(banner_manager, "get_banner_file", return_value=("", None)):
        status = await rbe.send_single_reaction_motivation(
            bot=bot,
            user_id=555666,
            text="<b>Silent promo</b>",
        )

    assert status == "delivered"
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs.get("disable_notification") is True


@pytest.mark.asyncio
async def test_periodic_publisher_broadcast_and_archive_are_silent():
    import periodic_publisher

    bot = AsyncMock()
    bot.send_media_group = AsyncMock(return_value=[MagicMock(message_id=1)])

    res_bcast = await periodic_publisher._send_media_group_resilient(
        bot, 12345, [MagicMock()], context="broadcast-part1"
    )
    assert isinstance(res_bcast, list)
    assert bot.send_media_group.call_args.kwargs.get("disable_notification") is True

    bot.send_media_group.reset_mock()
    res_arch = await periodic_publisher._send_media_group_resilient(
        bot, -100123, [MagicMock()], context="archive-part1"
    )
    assert isinstance(res_arch, list)
    assert bot.send_media_group.call_args.kwargs.get("disable_notification") is True


@pytest.mark.asyncio
async def test_author_reaction_notify_per_user_post_dedup():
    from aiogram.types import Chat, MessageReactionUpdated, ReactionTypeEmoji, User
    import handlers.message_router as mr
    import shared_state

    post_num = 998877
    author_id = 334455
    reactor_id = 667788
    board_id = "b"
    chat_id = 555111
    msg_id = 42

    shared_state.AUTHOR_NOTIFY_LIMIT_PER_MINUTE = 2
    mr._REACTION_DM_PAIR_COOLDOWN.clear()
    shared_state.author_reaction_notify_tracker.pop(author_id, None)
    shared_state.reaction_ratelimit.pop(reactor_id, None)

    b_entry = shared_state.board_data.setdefault(
        board_id,
        {
            "users": {"banned": set(), "active": set()},
            "shadow_mutes": {},
            "reaction_banned_users": set(),
            "reaction_rate_tracker": {},
            "reaction_queue": {},
        },
    )
    b_entry["reaction_rate_tracker"][reactor_id] = []
    b_entry["reaction_queue"][reactor_id] = []

    async with shared_state.storage_lock:
        shared_state.message_to_post[(chat_id, msg_id)] = post_num
        shared_state.post_to_messages[post_num] = {author_id: 700}
        shared_state.messages_storage[post_num] = {
            "author_id": author_id,
            "timestamp": time.time(),
            "content": {"text": "test", "reactions": {"users": {}}},
            "reactions": {"users": {}},
            "board_id": board_id,
        }

    class _HybridExec:
        def __call__(self, *a, **kw):
            return self

        async def __aenter__(self):
            cur = MagicMock()
            cur.fetchone = AsyncMock(return_value=(1,))
            return cur

        async def __aexit__(self, *a):
            return False

    mock_db = MagicMock()
    mock_db.execute = _HybridExec()
    bot = MagicMock()

    r1 = MessageReactionUpdated(
        chat=Chat(id=chat_id, type="private"),
        message_id=msg_id,
        date=datetime.now(UTC),
        old_reaction=[],
        new_reaction=[ReactionTypeEmoji(type="emoji", emoji="🔥")],
        user=User(id=reactor_id, is_bot=False, first_name="Anon"),
    )
    r2 = MessageReactionUpdated(
        chat=Chat(id=chat_id, type="private"),
        message_id=msg_id,
        date=datetime.now(UTC),
        old_reaction=[ReactionTypeEmoji(type="emoji", emoji="🔥")],
        new_reaction=[ReactionTypeEmoji(type="emoji", emoji="👍")],
        user=User(id=reactor_id, is_bot=False, first_name="Anon"),
    )

    try:
        with patch("handlers.message_router.is_admin", return_value=False), \
             patch("common.database.is_shadow_muted", new_callable=AsyncMock, return_value=False), \
             patch("handlers.message_router.update_post_content", new_callable=AsyncMock), \
             patch("handlers.message_router.get_pool", new_callable=AsyncMock, return_value=mock_db), \
             patch("handlers.message_router.send_author_reaction_notification", new_callable=AsyncMock) as mock_notify, \
             patch("handlers.message_router.execute_delayed_edit", new_callable=AsyncMock):
            await mr.handle_message_reaction(r1, board_id, bot=bot)
            shared_state.reaction_ratelimit.pop(reactor_id, None)
            await mr.handle_message_reaction(r2, board_id, bot=bot)
            await asyncio.sleep(0.05)

            assert mock_notify.await_count == 1
    finally:
        mr._REACTION_DM_PAIR_COOLDOWN.clear()
        shared_state.author_reaction_notify_tracker.pop(author_id, None)
        async with shared_state.storage_lock:
            shared_state.message_to_post.pop((chat_id, msg_id), None)
            shared_state.post_to_messages.pop(post_num, None)
            shared_state.messages_storage.pop(post_num, None)


@pytest.mark.asyncio
async def test_automated_broadcasters_set_is_sage_and_throttle_schedules(tmp_path, capsys):
    import main
    import delivery_manager
    import hentai_announce_helper as hah

    # 1. Hentai showcase & launch announce carry is_sage=True
    single = hah.build_showcase_content([(b"JPG", "photo", "jpg")], "sex")
    assert single is not None and single["is_sage"] is True
    group = hah.build_showcase_content([(b"A", "photo", "jpg"), (b"B", "photo", "jpg")], "sex")
    assert group is not None and group["is_sage"] is True

    # 2. delivery_manager.board_help_worker attaches is_sage=True
    help_enqueued = []
    h_sleeps = 0

    async def _help_sleep(_s):
        nonlocal h_sleeps
        h_sleeps += 1
        if h_sleeps >= 3:
            raise asyncio.CancelledError

    with patch.object(delivery_manager, "board_data", {"b": {"users": {"active": {101}, "banned": set()}}}), \
         patch.object(delivery_manager, "ENABLE_MULTILANG", False), \
         patch.object(delivery_manager, "message_queues", {}), \
         patch.object(delivery_manager, "current_deliveries", set()), \
         patch.object(delivery_manager, "create_post", new=AsyncMock(return_value=9101)), \
         patch.object(delivery_manager, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(delivery_manager, "update_post_content", new=AsyncMock()), \
         patch.object(delivery_manager, "enqueue_board_message", side_effect=lambda b, p: help_enqueued.append(p)), \
         patch.object(delivery_manager.shared_state, "GLOBAL_BOTS", {"b": MagicMock(id=77)}), \
         patch.object(main, "get_board_activity_last_hours", new=AsyncMock(return_value=10)), \
         patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("b.jpg", "fid_b", None))), \
         patch("random.randint", return_value=1), \
         patch("asyncio.sleep", side_effect=_help_sleep):
        await delivery_manager.board_help_worker("b")

    assert len(help_enqueued) == 1
    assert help_enqueued[0]["content"].get("is_sage") is True

    # 3. main.board_statistics_broadcaster attaches is_sage=True
    main_stats_enqueued = []
    ms_sleeps = 0

    async def _ms_sleep(_s):
        nonlocal ms_sleeps
        ms_sleeps += 1
        if ms_sleeps >= 3:
            raise asyncio.CancelledError

    with patch.object(main, "BOARDS", ["b"]), \
         patch.object(main, "BOARD_CONFIG", {"b": {"name": "/b/", "username": "@dvach_chatbot"}}), \
         patch.object(main, "board_data", {"b": {"users": {"active": {11}, "banned": set()}, "board_post_count": 5}}), \
         patch.object(main, "ENABLE_MULTILANG", False), \
         patch.object(main, "messages_storage", {}), \
         patch.object(main, "get_board_activity_last_hours", new=AsyncMock(return_value=120)), \
         patch("banner_manager.get_banner_delivery_payload", return_value=("st.jpg", "fid_s", None)), \
         patch.object(main, "create_post", new=AsyncMock(return_value=9102)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=lambda b, p: main_stats_enqueued.append(p)), \
         patch("asyncio.sleep", side_effect=_ms_sleep):
        try:
            await main.board_statistics_broadcaster()
        except asyncio.CancelledError:
            pass

    assert len(main_stats_enqueued) == 1
    assert main_stats_enqueued[0]["content"].get("is_sage") is True

    # 4. periodic_economy_broadcast fires ONLY at 10:00 UTC and sets is_sage=True
    econ_enqueued = []
    econ_sleeps = 0

    async def _econ_sleep(_s):
        nonlocal econ_sleeps
        econ_sleeps += 1
        if econ_sleeps >= 2:
            raise asyncio.CancelledError

    class _FakeExec:
        def __call__(self, *a, **kw):
            return self

        async def __aenter__(self):
            cur = MagicMock()
            cur.fetchone = AsyncMock(return_value=(100,))
            return cur

        async def __aexit__(self, *a):
            return False

    fake_pool = MagicMock()
    fake_pool.execute = _FakeExec()

    with patch.object(main, "board_data", {"b": {"users": {"active": {11}, "banned": set()}}}), \
         patch.object(main, "get_pool", new=AsyncMock(return_value=fake_pool)), \
         patch.object(main, "create_post", new=AsyncMock(return_value=9103)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=lambda b, p: econ_enqueued.append(p)), \
         patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("w.jpg", "fid_w", None))), \
         patch("asyncio.sleep", side_effect=_econ_sleep):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_economy_broadcast()

    captured = capsys.readouterr().out
    assert "10:00:00 UTC" in captured
    assert len(econ_enqueued) == 1
    assert econ_enqueued[0]["content"].get("is_sage") is True

    # 5. periodic_thread_digest skips /b/ at 12:00 UTC and posts silently at 20:00 UTC
    class _DayDatetime(real_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return real_dt.datetime(2026, 12, 26, 12, 0, 0, tzinfo=tz or UTC)

    digest_boards = []
    d_sleeps = 0

    async def _digest_sleep(_s):
        nonlocal d_sleeps
        d_sleeps += 1
        if d_sleeps >= 2:
            raise asyncio.CancelledError

    fake_threads = [{"thread_id": "100", "board_id": "thread", "title": "Hot thread", "posts_count": 12, "created_at": time.time()}]
    with patch("datetime.datetime", _DayDatetime), \
         patch.object(main, "board_data", {"thread": {"users": {"active": {1}, "banned": set()}}, "b": {"users": {"active": {2}, "banned": set()}}}), \
         patch("common.database.get_top_active_threads", new=AsyncMock(return_value=fake_threads)), \
         patch.object(main, "get_pool", new=AsyncMock(return_value=fake_pool)), \
         patch.object(main, "_filter_hot_threads_for_digest", new=AsyncMock(return_value=fake_threads)), \
         patch.object(main, "create_post", new=AsyncMock(return_value=9104)), \
         patch.object(main, "format_header", new=AsyncMock(return_value="hdr")), \
         patch.object(main, "update_post_content", new=AsyncMock()), \
         patch.object(main, "enqueue_board_message", side_effect=lambda b, p: digest_boards.append((b, p))), \
         patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("d.jpg", "fid_d", None))), \
         patch("asyncio.sleep", side_effect=_digest_sleep):
        with pytest.raises(asyncio.CancelledError):
            await main.periodic_thread_digest()

    assert [b for b, _ in digest_boards] == ["thread"]
    assert digest_boards[0][1]["content"].get("is_sage") is True

    # 6. Cross-board motivation cooldown blocks secondary board if _last_global < 3h
    mot_file = tmp_path / "motivation_broadcast_state.json"
    day_ts = real_dt.datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC).timestamp()  # 15:00 MSK
    mot_file.write_text(json.dumps({"_last_global": day_ts - 1800.0, "sex": day_ts - 60000.0}), encoding="utf-8")

    mot_sleep_calls = 0

    async def _mot_sleep(_s):
        nonlocal mot_sleep_calls
        mot_sleep_calls += 1
        if mot_sleep_calls >= 2:
            raise asyncio.CancelledError

    with patch.object(main, "_MOTIVATION_STATE_FILE", str(mot_file)), \
         patch.object(main, "_is_board_eligible_for_motivation", new=AsyncMock(return_value=True)), \
         patch.object(main, "_send_motivation_message", new=AsyncMock()) as mock_send_mot, \
         patch("time.time", return_value=day_ts), \
         patch("asyncio.sleep", side_effect=_mot_sleep):
        with pytest.raises(asyncio.CancelledError):
            await main._board_motivation_worker("sex")

    mock_send_mot.assert_not_awaited()
