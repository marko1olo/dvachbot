# -*- coding: utf-8 -*-
"""Targeted regression tests for Wave 15 Track C copy, privacy, and airdrop fixes."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import pathlib
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

import achievements_engine
import common.config as common_config
import daily_abu_airdrop_engine
import help_text
import my_wrapped_generator
import reaction_broadcast_engine as rbe
import stats_v2
from common.anon_identity import generate_anon_name


def _connect_isolated_ro(db_path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.mark.asyncio
async def test_stats_v2_excludes_isolated_users_from_all_4_leaderboards(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    norm_uid = 100001
    iso_uid = 200002

    # Seed secondary board for cross-board isolation FK
    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('a', '/a/')")
    # iso_uid is isolated on 'a' only — must still be excluded everywhere across boards
    await db.executemany(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, is_isolated) VALUES (?, ?, 1000.0, 10, 'active', ?)",
        [(norm_uid, "b", 0), (iso_uid, "a", 1), (iso_uid, "b", 0)],
    )
    # Posts for Nemesis Pairs (reply w/ swear word) and Attention Vampires
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (1, 'b', ?, ?, ?, 0)",
        (norm_uid, json.dumps({"text": "привет шиз"}), now_ts - 600),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, content, timestamp, is_shadow) VALUES (2, 'b', ?, 1, ?, ?, 0)",
        (iso_uid, json.dumps({"text": "хуй тебе"}), now_ts - 500),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, content, timestamp, is_shadow) VALUES (3, 'b', ?, 2, ?, ?, 0)",
        (norm_uid, json.dumps({"text": "сам шиз бля"}), now_ts - 400),
    )
    # Extra isolated post so iso_uid would rank #1 in Attention Vampires if unfiltered
    for pnum in range(10, 15):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (?, 'b', ?, ?, ?, 0)",
            (pnum, iso_uid, json.dumps({"text": "спам"}), now_ts - 300),
        )
    # Robbery tx where iso_uid would rank #1
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (?, 50000.0, 'rob', 'ограбление', ?)",
        (iso_uid, int(now_ts - 200)),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (?, 500.0, 'rob', 'ограбление', ?)",
        (norm_uid, int(now_ts - 150)),
    )
    await db.commit()

    db_path = pathlib.Path(common_config.DB_NAME)
    seen_econ_ids: list[int] = []
    seen_drama_ids: list[int] = []

    def _spy_name(target: list[int]):
        def _inner(uid: int, *args, **kwargs) -> str:
            target.append(int(uid))
            return generate_anon_name(uid, *args, **kwargs)
        return _inner

    # 1. Economy poster (Robbers branch)
    with (
        patch.object(stats_v2, "connect_ro_db", side_effect=lambda *a, **kw: _connect_isolated_ro(db_path)),
        patch.object(stats_v2, "generate_anon_name", side_effect=_spy_name(seen_econ_ids)),
    ):
        buf_econ = stats_v2.generate_economy_heists_poster()
        assert buf_econ.getbuffer().nbytes > 1000
    assert norm_uid in seen_econ_ids
    assert iso_uid not in seen_econ_ids

    # 2. Economy poster (Top Traders fallback branch — remove 'rob' rows)
    seen_traders_ids: list[int] = []
    await db.execute("DELETE FROM UserTransactions")
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (?, 99000.0, 'work', 'смена', ?)",
        (iso_uid, int(now_ts - 200)),
    )
    await db.execute(
        "INSERT INTO UserTransactions (user_id, amount, category, description, timestamp) VALUES (?, 700.0, 'work', 'смена', ?)",
        (norm_uid, int(now_ts - 150)),
    )
    await db.commit()
    with (
        patch.object(stats_v2, "connect_ro_db", side_effect=lambda *a, **kw: _connect_isolated_ro(db_path)),
        patch.object(stats_v2, "generate_anon_name", side_effect=_spy_name(seen_traders_ids)),
    ):
        buf_traders = stats_v2.generate_economy_heists_poster()
        assert buf_traders.getbuffer().nbytes > 1000
    assert norm_uid in seen_traders_ids
    assert iso_uid not in seen_traders_ids

    # 3. Drama poster (Nemesis Pairs + Attention Vampires)
    # Add a third non-isolated user so a visible nemesis pair exists while iso_uid pair is excluded
    norm_uid_2 = 100003
    await db.execute(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, is_isolated) VALUES (?, 'b', 100.0, 5, 'active', 0)",
        (norm_uid_2,),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, content, timestamp, is_shadow) VALUES (20, 'b', ?, 1, ?, ?, 0)",
        (norm_uid_2, json.dumps({"text": "бля какой шиз"}), now_ts - 100),
    )
    await db.commit()
    with (
        patch.object(stats_v2, "connect_ro_db", side_effect=lambda *a, **kw: _connect_isolated_ro(db_path)),
        patch.object(stats_v2, "generate_anon_name", side_effect=_spy_name(seen_drama_ids)),
    ):
        buf_drama = stats_v2.generate_drama_beef_poster()
        assert buf_drama.getbuffer().nbytes > 1000
    assert norm_uid in seen_drama_ids
    assert norm_uid_2 in seen_drama_ids
    assert iso_uid not in seen_drama_ids


def test_stats_v2_isolated_clause_safe_without_column():
    conn = sqlite3.connect(":memory:")
    try:
        cur = conn.cursor()
        cur.execute("CREATE TABLE Users (user_id INTEGER)")
        assert stats_v2._has_is_isolated_column(cur) is False
        assert stats_v2._isolated_exclusion_clause(cur, "Posts.author_id") == ""
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_my_wrapped_masks_isolated_top_partner_across_boards(isolated_test_db):
    db = isolated_test_db
    now_ts = time.time()
    caller_id = 300001
    iso_partner = 300002
    pub_partner = 300003

    await db.execute("INSERT OR IGNORE INTO Boards (board_id, name) VALUES ('sex', '/sex/')")
    await db.executemany(
        "INSERT INTO Users (user_id, board_id, balance, posts_count, status, is_isolated) VALUES (?, ?, 500.0, 5, 'active', ?)",
        [
            (caller_id, "b", 0),
            (iso_partner, "sex", 1),  # isolated on another board!
            (iso_partner, "b", 0),
            (pub_partner, "b", 0),
        ],
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (1, 'b', ?, '{}', ?, 0)",
        (iso_partner, now_ts - 500),
    )
    for pnum in (2, 3, 4):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, content, timestamp, is_shadow) VALUES (?, 'b', ?, 1, '{}', ?, 0)",
            (pnum, caller_id, now_ts - 400 + pnum),
        )
    await db.commit()

    db_path = pathlib.Path(common_config.DB_NAME)
    with patch.object(my_wrapped_generator, "connect_ro_db", side_effect=lambda *a, **kw: _connect_isolated_ro(db_path)):
        wrapped_iso = my_wrapped_generator.fetch_user_wrapped_data(caller_id)
    assert wrapped_iso["top_partner"] == "Анон"
    assert wrapped_iso["top_partner_cnt"] == 3

    # Non-isolated partner with more replies displays anon name
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp, is_shadow) VALUES (10, 'b', ?, '{}', ?, 0)",
        (pub_partner, now_ts - 300),
    )
    for pnum in (11, 12, 13, 14):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, author_id, reply_to_post_num, content, timestamp, is_shadow) VALUES (?, 'b', ?, 10, '{}', ?, 0)",
            (pnum, caller_id, now_ts - 200 + pnum),
        )
    await db.commit()
    with patch.object(my_wrapped_generator, "connect_ro_db", side_effect=lambda *a, **kw: _connect_isolated_ro(db_path)):
        wrapped_pub = my_wrapped_generator.fetch_user_wrapped_data(caller_id)
    assert wrapped_pub["top_partner"] == generate_anon_name(pub_partner).split("(")[0]
    assert wrapped_pub["top_partner_cnt"] == 4


def test_help_text_wave15_accuracy_and_site_offline_gating():
    # EN & JP /shoot escalation
    assert "1 hour" not in help_text.HELP_HUB_PAGES_EN["actions"]
    assert "15m→10m→5m→1m" in help_text.HELP_HUB_PAGES_EN["actions"]
    assert "1時間ミュート" not in help_text.HELP_HUB_PAGES_JP["actions"]
    assert "15分→10分→5分→1分" in help_text.HELP_HUB_PAGES_JP["actions"]

    # Achievements count matches catalog
    actual_ach = len(achievements_engine.ACHIEVEMENTS_CATALOG)
    assert any(f"{actual_ach} unique achievements" in s for s in help_text.MECHANICS_INFO_TEXT_EN)
    assert not any("12 unique achievements" in s for s in help_text.MECHANICS_INFO_TEXT_EN)

    # Typo & contradictory moderation/history claims fixed
    assert all("ДАРНКЕТ" not in s for s in help_text.CRIME_INFO_TEXT_RU)
    assert any("ДАРКНЕТ" in s for s in help_text.CRIME_INFO_TEXT_RU)
    assert all("нет истории сообщений" not in s for s in help_text.THREAD_PROMO_TEXT_RU)
    assert all("За содержание — никогда" not in s for s in help_text.THREAD_PROMO_TEXT_RU)
    assert all("no logs and no archives" not in s for s in help_text.THREAD_PROMO_TEXT_EN)
    assert all("Never content" not in s for s in help_text.THREAD_PROMO_TEXT_EN)

    # Static HENTAI_INFO_TEXT_* have no dead clickable tgach.top links
    for pool in (help_text.HENTAI_INFO_TEXT_RU, help_text.HENTAI_INFO_TEXT_EN, help_text.HENTAI_INFO_TEXT_JP):
        assert all('href="https://tgach.top' not in s for s in pool)

    sample_boards = {
        "b": {"name": "/b/", "username": "@dvach_chatbot", "description": "Random"},
        "soc": {"name": "/soc/", "description": "Social"},
    }

    with patch.object(common_config, "SITE_ONLINE", False):
        for lang, marker in (("ru", "временно оффлайн"), ("en", "temporarily offline"), ("jp", "一時停止中")):
            for cat in ("main", "settings", "boards"):
                page = help_text.get_help_hub_page(cat, lang=lang)
                assert 'href="https://tgach.top' not in page
                assert marker in page
            bl = help_text.generate_boards_list(sample_boards, lang=lang)
            assert 'href="https://tgach.top' not in bl
            assert marker in bl
            welcome2 = help_text.generate_secondary_welcome_message(sample_boards, lang=lang)
            assert 'href="https://tgach.top' not in welcome2
            assert marker in welcome2
            assert "/menu" in welcome2 and "/help" in welcome2

    with patch.object(common_config, "SITE_ONLINE", True):
        for lang in ("ru", "en", "jp"):
            assert 'href="https://tgach.top">tgach.top</a>' in help_text.get_help_hub_page("boards", lang=lang)
            assert 'href="https://tgach.top">tgach.top</a>' in help_text.generate_boards_list(sample_boards, lang=lang)
            assert 'href="https://tgach.top">tgach.top</a>' in help_text.generate_secondary_welcome_message(sample_boards, lang=lang)


@pytest.mark.asyncio
async def test_reaction_broadcast_docstring_and_msk_night_guard():
    assert "48-hour cooldown" in (rbe.send_reaction_motivation_broadcast.__doc__ or "")
    assert "12-hour" not in (rbe.send_reaction_motivation_broadcast.__doc__ or "")

    # 2027-01-02 00:30 UTC == 03:30 MSK (quiet hours 00:00-09:00 MSK)
    quiet_ts = datetime.datetime(2027, 1, 2, 0, 30, 0, tzinfo=datetime.timezone.utc).timestamp()
    sleeps: list[float] = []

    async def _fake_sleep(sec: float):
        sleeps.append(sec)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError

    with (
        patch.object(rbe, "_load_state", return_value={"last_broadcast_timestamp": 0.0}),
        patch.object(rbe, "send_reaction_motivation_broadcast", new=AsyncMock()) as mock_send,
        patch.object(rbe.time, "time", return_value=quiet_ts),
        patch.object(rbe.asyncio, "sleep", side_effect=_fake_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            await rbe.reaction_motivation_broadcast_loop(lambda: MagicMock(), interval_seconds=172800)

    mock_send.assert_not_awaited()
    assert len(sleeps) == 2
    # Wait until 09:00 MSK from 03:30 MSK = 5.5h = 19800s
    assert sleeps[1] == pytest.approx(19800.0, abs=1.0)


@pytest.mark.asyncio
async def test_daily_airdrop_single_archive_forward_and_pm_error_logging(isolated_test_db, caplog):
    assert "5k-8k" in (daily_abu_airdrop_engine.run_daily_economy_housekeeping.__doc__ or "")
    assert "15k-35k" not in (daily_abu_airdrop_engine.run_daily_economy_housekeeping.__doc__ or "")

    db = isolated_test_db
    now_ts = time.time()
    await db.execute(
        "INSERT INTO GlobalStats (key, value) VALUES ('abu_yacht_fund', '500000') "
        "ON CONFLICT(key) DO UPDATE SET value = '500000'"
    )
    uids = [91001, 91002]
    for uid in uids:
        await db.execute(
            "INSERT INTO Users (user_id, board_id, balance, posts_count, status) VALUES (?, 'b', 0, 5, 'active')",
            (uid,),
        )
        for i in range(3):
            await db.execute(
                "INSERT INTO Posts (board_id, author_id, content, timestamp, is_shadow) VALUES ('b', ?, '{}', ?, 0)",
                (uid, now_ts - 100 - i * 5),
            )
    await db.commit()

    def _bot_send_side_effect(chat_id: int, **kwargs):
        method = SendMessage(chat_id=chat_id, text="test")
        if chat_id == uids[0]:
            raise TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=7)
        raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")

    mock_bot = MagicMock()
    mock_bot.id = 42
    mock_bot.send_message = AsyncMock(side_effect=_bot_send_side_effect)

    spawned_coros = []

    def _capture_spawn(coro, *args, **kwargs):
        spawned_coros.append(coro)
        return MagicMock()

    b_data_mock = {
        "b": {"users": {"active": {91001}, "banned": set()}},
        "thread": {"users": {"active": {91002}, "banned": set()}},
    }

    with (
        patch("common.db_pool.get_pool", return_value=db),
        patch("shared_state.board_data", b_data_mock),
        patch("shared_state.GLOBAL_BOTS", {"b": mock_bot, "thread": mock_bot}),
        patch("shared_state.enqueue_board_message", new=AsyncMock()),
        patch("archive_manager._forward_post_to_realtime_archive", new=AsyncMock()) as mock_fwd,
        patch("common.task_manager.spawn_task", side_effect=_capture_spawn),
        caplog.at_level(logging.INFO, logger="daily_abu_airdrop"),
    ):
        res = await daily_abu_airdrop_engine.execute_daily_airdrop(db, {"b": mock_bot})
        assert res["status"] == "success"
        # Run spawned coros (1 archive forward + 1 PM/alerts task)
        for coro in spawned_coros:
            await coro

    # Archive forward fired ONCE (for 'b'), not twice (for 'b' and 'thread')
    mock_fwd.assert_awaited_once()
    assert mock_fwd.call_args.kwargs["board_id"] == "b"

    # Both RetryAfter and Forbidden logged cleanly
    log_text = caplog.text
    assert "Flood wait sending PM" in log_text and "retry_after=7" in log_text
    assert "blocked bot (PM skipped)" in log_text
