# -*- coding: utf-8 -*-
"""Wave 20 Track 5 regression tests for extreme_defense_engine and post_helpers."""

import json
import logging
import time
from types import SimpleNamespace
from unittest import mock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

import extreme_defense_engine as ede
import post_helpers
from shared_state import board_data, messages_storage


@pytest.mark.asyncio
async def test_lockdown_escapes_html_logs_alert_failure_and_dedups_posts(isolated_test_db, caplog):
    db = isolated_test_db
    author_id = 92001001
    board_id = "b"
    sha_extra = "1" * 64
    fid_extra = "fid_multi_strike_extra"

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, ?, 'user', 0)",
        (author_id, board_id),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, created_at) VALUES (?, ?, 'photo', ?)",
        (sha_extra, fid_extra, time.time()),
    )
    await db.commit()

    ede._EXTREME_STRIKES_CACHE[author_id] = [
        {"post_num": 9101, "category": "GURO", "file_id": "", "file_ids": [fid_extra], "ts": time.time()}
    ]
    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()
    del_single = mock.AsyncMock(side_effect=[1, 0])
    del_user = mock.AsyncMock(return_value=0)
    logged = []

    async def fake_log(source, msg):
        logged.append(msg)

    try:
        with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", side_effect=fake_log), \
             mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={10001}), \
             mock.patch("post_helpers.delete_single_post", del_single), \
             mock.patch("post_helpers.delete_user_posts", del_user), \
             mock.patch("main.delete_single_post", del_single), \
             mock.patch("main.delete_user_posts", del_user):
            await ede.execute_extreme_lockdown(
                bot=bot_mock,
                author_id=author_id,
                board_id=board_id,
                category="REAL_GORE",
                reason="tag <script>&evil",
                offending_post_nums=[9101, 9101, 9102],
                permanent=False,
            )

        # Deduplicated offending_post_nums: 9101 called once (returns 1), 9102 once (returns 0)
        assert [c.args[0] for c in del_single.call_args_list] == [9101, 9102]
        # file_ids list from strike cache was banned in BannedHashes
        async with db.execute("SELECT reason FROM BannedHashes WHERE hash_value = ?", (sha_extra,)) as cur:
            row = await cur.fetchone()
            assert row is not None and "auto_real_gore" in row[0]

        # Alert HTML-escaped and deleted_count reflects truthy return (1, not 3)
        alert_text = bot_mock.send_message.call_args.args[1]
        assert "&lt;script&gt;&amp;evil" in alert_text
        assert "<script>" not in alert_text
        assert "Удалено постов:</b> 1 " in alert_text
        assert any("tag <script>&evil" in m for m in logged if "AUTO-SHADOWMUTE" in m)

        # When all admin alerts fail, error is logged (never silently swallowed)
        bot_fail = mock.AsyncMock()
        bot_fail.send_message = mock.AsyncMock(side_effect=RuntimeError("tg down"))
        with caplog.at_level(logging.WARNING, logger="extreme_defense"), \
             mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", side_effect=fake_log), \
             mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={10001}), \
             mock.patch("extreme_defense_engine.register_extreme_strike", side_effect=RuntimeError("meta fail")), \
             mock.patch("post_helpers.delete_single_post", mock.AsyncMock(return_value=0)), \
             mock.patch("post_helpers.delete_user_posts", mock.AsyncMock(return_value=0)), \
             mock.patch("main.delete_single_post", mock.AsyncMock(return_value=0)), \
             mock.patch("main.delete_user_posts", mock.AsyncMock(return_value=0)):
            await ede.execute_extreme_lockdown(
                bot=bot_fail,
                author_id=author_id,
                board_id=board_id,
                category="COPRO",
                reason="reason text",
                offending_post_nums=[9103],
                permanent=False,
            )
        assert "Lockdown alert failed for ALL" in caplog.text
        assert "Failed to persist strike metadata" in caplog.text
    finally:
        ede._EXTREME_STRIKES_CACHE.pop(author_id, None)


@pytest.mark.asyncio
async def test_process_file_extreme_defense_preserves_explicit_anon_post_num(isolated_test_db):
    db = isolated_test_db
    shared_fid = "fid_reused_anon_and_user"
    anon_post = 92001
    user_post = 92002
    other_user_id = 92009999

    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, 'b', 'user', 0)",
        (other_user_id,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', 0, ?, '{}', 0)",
        (anon_post, time.time() - 60),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', ?, ?, '{}', 0)",
        (user_post, other_user_id, time.time() - 10),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (?, 'photo', ?)",
        (user_post, shared_fid),
    )
    await db.commit()

    with mock.patch("extreme_defense_engine.log_global_event", new_callable=mock.AsyncMock):
        res = await ede.process_file_extreme_defense(
            bot=None,
            file_id=shared_fid,
            tags="photo, real_life, coprophilia, feces, scat, human",
            description="anon shock upload",
            post_num=anon_post,
            author_id=0,
            board_id="b",
        )
    assert res is True

    # Explicit anon post was shadowed, while unrelated later user sharing same file_id was NOT punished/struck
    async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = ?", (anon_post,)) as cur:
        assert (await cur.fetchone())[0] == 1
    assert other_user_id not in ede._EXTREME_STRIKES_CACHE


@pytest.mark.asyncio
async def test_zero_tolerance_shadows_post_without_postfiles_and_logs_error_on_fail(isolated_test_db, caplog):
    db = isolated_test_db
    author_id = 92002002
    post_num = 92010
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, shadow_ban_media) VALUES (?, 'b', 'user', 0)",
        (author_id,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', ?, ?, '{}', 0)",
        (post_num, author_id, time.time()),
    )
    await db.commit()

    try:
        with mock.patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=mock.AsyncMock):
            res = await ede.process_file_extreme_defense(
                bot=None,
                file_id="fid_zt_no_pf",
                tags="csam",
                description="zt test",
                post_num=post_num,
                author_id=author_id,
                board_id="b",
            )
        assert res is True
        async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = ?", (post_num,)) as cur:
            assert (await cur.fetchone())[0] == 1

        with caplog.at_level(logging.WARNING, logger="extreme_defense"), \
             mock.patch("extreme_defense_engine._ensure_post_shadowed", new=mock.AsyncMock(return_value=(False, []))), \
             mock.patch("extreme_defense_engine.execute_extreme_lockdown", new_callable=mock.AsyncMock):
            await ede.process_file_extreme_defense(
                bot=None,
                file_id="fid_zt_fail",
                tags="csam",
                description="zt shadow fail",
                post_num=9999999,
                author_id=author_id,
                board_id="b",
            )
        assert "Failed to confirm shadow hide before ZERO-TOLERANCE lockdown" in caplog.text
    finally:
        ede._EXTREME_STRIKES_CACHE.pop(author_id, None)


@pytest.mark.asyncio
async def test_alert_helpers_log_error_when_all_admins_fail(caplog):
    bot = mock.AsyncMock()
    bot.send_message = mock.AsyncMock(side_effect=RuntimeError("blocked"))
    bot.send_photo = mock.AsyncMock(side_effect=RuntimeError("blocked"))

    with caplog.at_level(logging.ERROR, logger="extreme_defense"), \
         mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={111, 222}):
        cnt1 = await ede.send_auto_snitch_alert(bot, user_id=55, board_id="b", post_num=10, reason="test")
        cnt2 = await ede.send_safety_review_to_admins(
            bot, image_bytes=b"x" * 100, file_id="fid_x", reason="test", post_num=10, author_id=55, board_id="b"
        )
    assert cnt1 == 0 and cnt2 == 0
    assert "Alert delivery failed for ALL" in caplog.text
    assert "Review delivery failed for ALL" in caplog.text


@pytest.mark.asyncio
async def test_clear_user_extreme_strikes_preserves_corrupt_json(isolated_test_db, caplog):
    db = isolated_test_db
    uid = 92003003
    await db.execute(
        "INSERT INTO Users (user_id, board_id, active_items) VALUES (?, 'b', '{bad json')",
        (uid,),
    )
    await db.commit()
    with caplog.at_level(logging.DEBUG, logger="extreme_defense"):
        await ede.clear_user_extreme_strikes(uid, board_id="b")
    async with db.execute("SELECT active_items FROM Users WHERE user_id = ?", (uid,)) as cur:
        assert (await cur.fetchone())[0] == "{bad json"
    assert "Corrupt active_items JSON" in caplog.text


@pytest.mark.asyncio
async def test_safe_edit_helpers_log_errors_retry_media_and_honor_flags(caplog):
    bot = mock.AsyncMock()
    bot.edit_message_text = mock.AsyncMock(
        side_effect=TelegramBadRequest(method=mock.MagicMock(), message="Bad Request: some unknown error")
    )
    bot.edit_message_caption = mock.AsyncMock(
        side_effect=TelegramBadRequest(method=mock.MagicMock(), message="Bad Request: another error")
    )
    bot.edit_message_media = mock.AsyncMock(
        side_effect=[
            TelegramRetryAfter(method=mock.MagicMock(), message="Flood control", retry_after=0.01),
            True,
        ]
    )

    with caplog.at_level(logging.DEBUG, logger="runtime"):
        assert await post_helpers.safe_edit_message_text(bot, 1, 2, "hi") is None
        assert await post_helpers.safe_edit_message_caption(bot, 1, 2, "cap") is None
        assert await post_helpers.safe_edit_message_media(bot, 1, 2, object()) is True

    assert "safe_edit_message_text bad request" in caplog.text
    assert "safe_edit_message_caption bad request" in caplog.text
    assert bot.edit_message_media.call_count == 2

    # fallback_to_caption=False must NOT call edit_message_caption
    bot2 = mock.AsyncMock()
    bot2.edit_message_text = mock.AsyncMock(
        side_effect=TelegramBadRequest(method=mock.MagicMock(), message="there is no text in the message to edit")
    )
    bot2.edit_message_caption = mock.AsyncMock(return_value=True)
    res = await post_helpers.safe_edit_message(bot2, 1, 2, "hi", fallback_to_caption=False)
    assert res is None
    assert bot2.edit_message_caption.call_count == 0


def test_quote_info_from_content_handles_file_path_and_voice_bytes():
    q1 = post_helpers._quote_info_from_content({"type": "photo", "file_path": "/tmp/media_1.jpg", "caption": "hi"})
    assert q1["files"] == [{"type": "photo"}]
    q2 = post_helpers._quote_info_from_content({"type": "voice", "voice_bytes": b"ogg"})
    assert q2["files"] == [{"type": "voice"}]


@pytest.mark.asyncio
async def test_delete_helpers_channel_fallback_pm_gather_and_queue_cleanup(isolated_test_db):
    db = isolated_test_db
    post_num = 92050
    uid = 92004004
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content) VALUES (?, 'b', ?, ?, '{}')",
        (post_num, uid, time.time()),
    )
    await db.execute(
        "INSERT INTO ChannelCopies (post_num, channel_id, message_id) VALUES (?, -100777, 555)",
        (post_num,),
    )
    await db.commit()

    archive_bot = mock.AsyncMock()
    archive_bot.delete_message = mock.AsyncMock(side_effect=RuntimeError("no rights"))
    fallback_bot = mock.AsyncMock()
    fallback_bot.delete_message = mock.AsyncMock(return_value=True)

    messages_storage[post_num] = {"board_id": "b", "content": {}}
    board_data.setdefault("b", {})
    with mock.patch.dict(post_helpers.GLOBAL_BOTS, {post_helpers.ARCHIVE_POSTING_BOT_ID: archive_bot, "b": fallback_bot}, clear=False):
        deleted = await post_helpers.delete_single_post(post_num, fallback_bot)
    assert deleted >= 1
    assert archive_bot.delete_message.called
    assert fallback_bot.delete_message.called

    # _delete_posts_from_pm_api survives one exception without aborting remaining tasks
    async def flaky_del(bot_inst, target_uid, mid, b_id=None):
        if mid == 1:
            raise RuntimeError("boom")
        return True

    with mock.patch("post_helpers._delete_message_with_retries", side_effect=flaky_del):
        cnt = await post_helpers._delete_posts_from_pm_api(
            [(10, 1, "b"), (10, 2, "b"), (10, 3, "b")], fallback_bot
        )
    assert cnt == 2

    # delete_user_posts cleans delivery queues and spooled media
    purge_mock = mock.MagicMock()
    cleanup_mock = mock.MagicMock()
    with mock.patch("post_helpers._delete_user_posts_from_db", new=mock.AsyncMock(return_value=([92051], [], []))), \
         mock.patch("post_helpers._delete_posts_from_channels", new=mock.AsyncMock()), \
         mock.patch("post_helpers._delete_posts_from_pm_api", new=mock.AsyncMock(return_value=0)), \
         mock.patch("delivery_manager.purge_deleted_post_from_delivery_queues", purge_mock), \
         mock.patch("delivery_manager._cleanup_delivery_media", cleanup_mock):
        res_cnt = await post_helpers.delete_user_posts(fallback_bot, uid, 15, "b")
    assert res_cnt == 1
    purge_mock.assert_called_once_with(92051, "b")
    cleanup_mock.assert_called_once()
    assert cleanup_mock.call_args.args == (92051,)


@pytest.mark.asyncio
async def test_veteran_over_100_posts_gets_4_silent_shadow_strikes_then_lockdown(isolated_test_db):
    db = isolated_test_db
    uid = 92005001
    # 70 on /b/ + 80 on /a/ = 150 > 100 total posts across boards
    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('a', 'Anime', 'Test Board')"
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, posts_count, shadow_ban_media) VALUES (?, 'b', 'user', 70, 0)",
        (uid,),
    )
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, posts_count, shadow_ban_media) VALUES (?, 'a', 'user', 80, 0)",
        (uid,),
    )
    for pnum in (93001, 93002, 93003, 93004):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', ?, ?, '{}', 0)",
            (pnum, uid, time.time()),
        )
    await db.commit()

    bot_mock = mock.AsyncMock()
    bot_mock.send_message = mock.AsyncMock()
    snitch_mock = mock.AsyncMock(return_value=1)
    lockdown_mock = mock.AsyncMock()
    logged = []

    async def fake_log(_src, msg):
        logged.append(msg)

    try:
        with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", side_effect=fake_log), \
             mock.patch("extreme_defense_engine.send_auto_snitch_alert", snitch_mock), \
             mock.patch("extreme_defense_engine.execute_extreme_lockdown", lockdown_mock), \
             mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={10001}):
            # Strikes 1, 2, 3: silently shadow-hidden, NO snitch alert, NO lockdown
            for idx, pnum in enumerate((93001, 93002, 93003), start=1):
                res = await ede.process_file_extreme_defense(
                    bot=bot_mock,
                    file_id=f"fid_vet_{idx}",
                    tags="photo, real_life, coprophilia, feces, scat, human",
                    description="vet scat",
                    post_num=pnum,
                    author_id=uid,
                    board_id="b",
                )
                assert res is True
                async with db.execute("SELECT is_shadow FROM Posts WHERE post_num = ?", (pnum,)) as cur:
                    assert (await cur.fetchone())[0] == 1
                assert snitch_mock.call_count == 0
                assert lockdown_mock.call_count == 0
                assert any(f"STRIKE {idx}/4 (silent veteran)" in m for m in logged)

            # Strike 4: triggers 24h lockdown (permanent=False, strike_threshold=4)
            res4 = await ede.process_file_extreme_defense(
                bot=bot_mock,
                file_id="fid_vet_4",
                tags="anime, guro",
                description="vet guro",
                post_num=93004,
                author_id=uid,
                board_id="b",
            )
            assert res4 is True
            assert lockdown_mock.call_count == 1
            kw = lockdown_mock.call_args.kwargs
            assert kw["permanent"] is False
            assert kw["strike_threshold"] == 4
            assert sorted(kw["offending_post_nums"]) == [93001, 93002, 93003, 93004]
            assert snitch_mock.call_count == 0

        # Verify execute_extreme_lockdown alert copy reflects >=4 strikes (not >=2)
        with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", side_effect=fake_log), \
             mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={10001}), \
             mock.patch("post_helpers.delete_single_post", mock.AsyncMock(return_value=0)), \
             mock.patch("post_helpers.delete_user_posts", mock.AsyncMock(return_value=0)), \
             mock.patch("main.delete_single_post", mock.AsyncMock(return_value=0)), \
             mock.patch("main.delete_user_posts", mock.AsyncMock(return_value=0)):
            await ede.execute_extreme_lockdown(
                bot=bot_mock,
                author_id=uid,
                board_id="b",
                category="GURO",
                reason="4th strike",
                offending_post_nums=[93004],
                permanent=False,
                strike_threshold=4,
            )
        assert ">=4 страйков за 48ч" in bot_mock.send_message.call_args.args[1]
    finally:
        ede._EXTREME_STRIKES_CACHE.pop(uid, None)


@pytest.mark.asyncio
async def test_boundary_100_posts_stays_on_2_strike_policy(isolated_test_db):
    db = isolated_test_db
    uid = 92005002
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, posts_count, shadow_ban_media) VALUES (?, 'b', 'user', 100, 0)",
        (uid,),
    )
    for pnum in (93011, 93012):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', ?, ?, '{}', 0)",
            (pnum, uid, time.time()),
        )
    await db.commit()

    bot_mock = mock.AsyncMock()
    snitch_mock = mock.AsyncMock(return_value=1)
    lockdown_mock = mock.AsyncMock()
    try:
        with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", new_callable=mock.AsyncMock), \
             mock.patch("extreme_defense_engine.send_auto_snitch_alert", snitch_mock), \
             mock.patch("extreme_defense_engine.execute_extreme_lockdown", lockdown_mock), \
             mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={10001}):
            assert await ede.get_extreme_strike_threshold(uid) == 2
            await ede.process_file_extreme_defense(
                bot=bot_mock,
                file_id="fid_bnd_1",
                tags="anime, guro",
                description="bnd 1",
                post_num=93011,
                author_id=uid,
                board_id="b",
            )
            assert snitch_mock.call_count == 1
            assert "Страйк 1/2" in snitch_mock.call_args.kwargs["reason"]
            assert lockdown_mock.call_count == 0

            await ede.process_file_extreme_defense(
                bot=bot_mock,
                file_id="fid_bnd_2",
                tags="anime, guro",
                description="bnd 2",
                post_num=93012,
                author_id=uid,
                board_id="b",
            )
            assert lockdown_mock.call_count == 1
            assert lockdown_mock.call_args.kwargs["strike_threshold"] == 2
    finally:
        ede._EXTREME_STRIKES_CACHE.pop(uid, None)


@pytest.mark.asyncio
async def test_veteran_zero_tolerance_csam_still_instant_permanent_lockdown(isolated_test_db):
    db = isolated_test_db
    uid = 92005003
    pnum = 93021
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, posts_count, shadow_ban_media) VALUES (?, 'b', 'user', 500, 0)",
        (uid,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, timestamp, content, is_shadow) VALUES (?, 'b', ?, ?, '{}', 0)",
        (pnum, uid, time.time()),
    )
    await db.commit()

    lockdown_mock = mock.AsyncMock()
    try:
        with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", new_callable=mock.AsyncMock), \
             mock.patch("extreme_defense_engine.execute_extreme_lockdown", lockdown_mock), \
             mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={10001}):
            res = await ede.process_file_extreme_defense(
                bot=mock.AsyncMock(),
                file_id="fid_vet_csam",
                tags="csam",
                description="zt vet",
                post_num=pnum,
                author_id=uid,
                board_id="b",
            )
        assert res is True
        assert lockdown_mock.call_count == 1
        assert lockdown_mock.call_args.kwargs["permanent"] is True
    finally:
        ede._EXTREME_STRIKES_CACHE.pop(uid, None)


@pytest.mark.asyncio
async def test_veteran_strike_alerts_admins_if_shadow_hide_fails(isolated_test_db):
    db = isolated_test_db
    uid = 92005004
    await db.execute(
        "INSERT INTO Users (user_id, board_id, role, posts_count, shadow_ban_media) VALUES (?, 'b', 'user', 250, 0)",
        (uid,),
    )
    await db.commit()

    snitch_mock = mock.AsyncMock(return_value=1)
    lockdown_mock = mock.AsyncMock()
    try:
        with mock.patch("extreme_defense_engine.get_pool", return_value=db), \
             mock.patch("extreme_defense_engine.log_global_event", new_callable=mock.AsyncMock), \
             mock.patch("extreme_defense_engine._ensure_post_shadowed", new=mock.AsyncMock(return_value=(False, []))), \
             mock.patch("extreme_defense_engine.send_auto_snitch_alert", snitch_mock), \
             mock.patch("extreme_defense_engine.execute_extreme_lockdown", lockdown_mock), \
             mock.patch("extreme_defense_engine.get_all_admin_ids", return_value={10001}):
            res = await ede.process_file_extreme_defense(
                bot=mock.AsyncMock(),
                file_id="fid_vet_fail_shadow",
                tags="photo, real_life, coprophilia, feces, scat, human",
                description="fail hide",
                post_num=93031,
                author_id=uid,
                board_id="b",
            )
        assert res is True
        assert lockdown_mock.call_count == 0
        assert snitch_mock.call_count == 1
        assert "Страйк 1/4" in snitch_mock.call_args.kwargs["reason"]
        assert "НЕ УДАЛОСЬ" not in snitch_mock.call_args.kwargs["reason"]
        assert "Не удалось подтвердить скрытие" in snitch_mock.call_args.kwargs["extra_info"]
    finally:
        ede._EXTREME_STRIKES_CACHE.pop(uid, None)
