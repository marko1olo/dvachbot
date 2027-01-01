# -*- coding: utf-8 -*-
"""Wave 10 Worker C tests: board-menu folding and daily_digest candidate ordering."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import types
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
import pytest

from common.board_config import BOARD_CONFIG
import daily_digest
import main as bot_main
import shared_state

LIVE_30D_COUNTS = {
    "b": 24702,
    "sex": 1030,
    "thread": 136,
    "a": 39,
    "int": 26,
    "vg": 20,
    "meta": 16,
    "po": 8,
    "ai": 2,
    "v": 2,
    "news": 1,
}

EXPECTED_ACTIVE_ORDER = [
    "b", "sex", "thread", "a", "int", "vg", "meta", "po", "ai", "v", "news",
]

EXPECTED_QUIET_BOARDS = {
    "au", "biz", "bunker", "fa", "fit", "h", "me", "mu",
    "sci", "soc", "tech", "tv", "vt", "wh40k", "x",
}


def _all_buttons(markup: types.InlineKeyboardMarkup) -> list[types.InlineKeyboardButton]:
    return [btn for row in markup.inline_keyboard for btn in row]


def _make_digest_stats(date_str: str = "2026-12-25") -> daily_digest.DailyReactionStats:
    return daily_digest.DailyReactionStats(
        digest_date=date_str,
        start_ts=1766620800.0,
        end_ts=1766707200.0,
        total_posts=15,
        total_reactions=40,
        positive_reactions_total=25,
        negative_reactions_total=10,
        thinking_reactions_total=5,
        based_op_id=12345,
        based_op_reactions=10,
        clown_id=23456,
        clown_reactions=5,
        sacred_pasta_post_num=999,
        sacred_pasta_author_id=34567,
        sacred_pasta_reactions=4,
        sacred_pasta_snippet="Тестовая паста для проверки порядка каналов.",
    )


def test_partition_boards_live_counts_zero_lost_and_sorted():
    active, quiet = bot_main.partition_boards_for_menu(BOARD_CONFIG, LIVE_30D_COUNTS)
    active_ids = [b_id for b_id, _ in active]

    assert active_ids == EXPECTED_ACTIVE_ORDER
    assert active[0] == ("b", 24702)
    assert active[1] == ("sex", 1030)
    assert set(quiet) == EXPECTED_QUIET_BOARDS
    # Quiet Telegram-bot board (/tech/) is surfaced ahead of web-only quiet boards
    assert quiet[0] == "tech"
    # Zero lost boards and zero overlap
    non_test_boards = {b for b in BOARD_CONFIG if b != "test"}
    assert set(active_ids) | set(quiet) == non_test_boards
    assert set(active_ids).isdisjoint(quiet)


def test_partition_boards_curated_fallback_when_counts_none():
    active, quiet = bot_main.partition_boards_for_menu(BOARD_CONFIG, None)
    active_ids = [b_id for b_id, _ in active]

    assert active_ids == EXPECTED_ACTIVE_ORDER
    assert all(cnt is None for _, cnt in active)
    assert set(quiet) == EXPECTED_QUIET_BOARDS
    assert set(active_ids) | set(quiet) == {b for b in BOARD_CONFIG if b != "test"}


@pytest.mark.parametrize(
    ("lang", "expected_count", "expected_fold_word"),
    [
        ("ru", "24 702", "Тихие доски"),
        ("en", "24,702", "Quiet boards"),
        ("jp", "24,702", "静かな板"),
    ],
)
def test_format_boards_menu_text_folds_quiet_and_preserves_all_boards_multilang(
    lang: str,
    expected_count: str,
    expected_fold_word: str,
):
    active_text = bot_main.format_boards_menu_text(
        BOARD_CONFIG, LIVE_30D_COUNTS, lang=lang, show_quiet=False
    )
    quiet_text = bot_main.format_boards_menu_text(
        BOARD_CONFIG, LIVE_30D_COUNTS, lang=lang, show_quiet=True
    )

    assert len(active_text) < 4096
    assert len(quiet_text) < 4096

    # Active view shows live boards + exact count + folded indicator
    for active_id in ("b", "sex", "thread", "a", "int", "vg", "po"):
        assert f"/{active_id}/" in active_text
    assert expected_count in active_text
    assert expected_fold_word in active_text
    assert "(15)" in active_text
    assert active_text.index("/b/") < active_text.index("/sex/") < active_text.index("/a/")

    # Zero-post quiet boards are folded out of the default active view
    for quiet_id in EXPECTED_QUIET_BOARDS:
        assert f"<b>/{quiet_id}/</b>" not in active_text
        assert f"<b>/{quiet_id}/</b>" in quiet_text

    # Quiet TG bot board retains its handle
    assert "@tgach_tech_bot" in quiet_text

    # Curated fallback omits fabricated counts
    fallback_text = bot_main.format_boards_menu_text(
        BOARD_CONFIG, None, lang=lang, show_quiet=False
    )
    assert expected_count not in fallback_text
    assert expected_fold_word in fallback_text
    assert "/b/" in fallback_text


@pytest.mark.asyncio
async def test_get_board_menu_counts_reads_db_and_caches_10m(isolated_test_db, monkeypatch):
    db = isolated_test_db
    now_ts = time.time()
    old_ts = now_ts - 40 * 86400.0

    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, settings) VALUES (?, ?, '{}')",
        ("b", "/b/"),
    )
    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, settings) VALUES (?, ?, '{}')",
        ("sex", "/sex/"),
    )
    await db.execute(
        "INSERT OR IGNORE INTO Boards (board_id, name, settings) VALUES (?, ?, '{}')",
        ("wh40k", "/wh40k/"),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (1, "b", 10, '{"text": "fresh b"}', now_ts - 100),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (2, "b", 11, '{"text": "fresh b2"}', now_ts - 50),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (3, "sex", 12, '{"text": "fresh sex"}', now_ts - 20),
    )
    await db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, ?, ?, ?, ?)",
        (4, "wh40k", 13, '{"text": "old wh40k"}', old_ts),
    )

    counts = await bot_main.get_board_menu_counts(db=db, use_cache=False)
    assert counts == {"b": 2, "sex": 1}

    # Verify 10-minute cache reuses cached dict and refreshes after TTL expires
    clock = {"now": 1000.0}
    monkeypatch.setattr(bot_main.time, "monotonic", lambda: clock["now"])
    monkeypatch.setitem(bot_main._BOARD_MENU_COUNTS_CACHE, "ts", None)
    monkeypatch.setitem(bot_main._BOARD_MENU_COUNTS_CACHE, "counts", None)

    mock_get_pool = AsyncMock(return_value=db)
    with patch.object(bot_main, "get_pool", mock_get_pool):
        first = await bot_main.get_board_menu_counts()
        assert first == {"b": 2, "sex": 1}
        assert mock_get_pool.await_count == 1

        clock["now"] = 1000.0 + bot_main.BOARD_MENU_COUNTS_TTL_SEC - 10.0
        second = await bot_main.get_board_menu_counts()
        assert second == {"b": 2, "sex": 1}
        assert mock_get_pool.await_count == 1

        clock["now"] = 1000.0 + bot_main.BOARD_MENU_COUNTS_TTL_SEC + 1.0
        third = await bot_main.get_board_menu_counts()
        assert third == {"b": 2, "sex": 1}
        assert mock_get_pool.await_count == 2

    # Failure fallback returns None cleanly without overwriting cache with None
    monkeypatch.setitem(bot_main._BOARD_MENU_COUNTS_CACHE, "ts", None)
    monkeypatch.setitem(bot_main._BOARD_MENU_COUNTS_CACHE, "counts", None)
    with patch.object(bot_main, "get_pool", AsyncMock(side_effect=RuntimeError("db down"))):
        fallback = await bot_main.get_board_menu_counts()
    assert fallback is None
    assert bot_main._BOARD_MENU_COUNTS_CACHE["counts"] is None


def test_get_help_keyboard_boards_and_quiet_callback_routing(monkeypatch):
    kb_active = bot_main.get_help_keyboard("boards", "b", "ru", quiet_count=15)
    btns_active = _all_buttons(kb_active)
    cb_active = [b.callback_data for b in btns_active if b.callback_data]

    assert "help:boards_quiet" in cb_active
    assert "help:main" in cb_active
    assert "menu_main" in cb_active
    quiet_btn = next(b for b in btns_active if b.callback_data == "help:boards_quiet")
    assert "Тихие доски (15)" in quiet_btn.text
    for data in cb_active:
        assert len(data.encode("utf-8")) <= 64

    # When zero quiet boards exist, the fold button is omitted
    kb_no_quiet = bot_main.get_help_keyboard("boards", "b", "ru", quiet_count=0)
    assert "help:boards_quiet" not in [b.callback_data for b in _all_buttons(kb_no_quiet)]

    # Quiet page offers return to active boards + menu_threads (when SITE_ONLINE=False) + help:main + menu_main
    kb_quiet = bot_main.get_help_keyboard("boards_quiet", "b", "ru", quiet_count=15)
    cb_quiet = [b.callback_data for b in _all_buttons(kb_quiet) if b.callback_data]
    assert cb_quiet == ["help:boards", "menu_threads", "help:main", "menu_main"]

    # EN / JP labels (JP requires ENABLE_MULTILANG=True)
    kb_en = bot_main.get_help_keyboard("boards", "int", "en", quiet_count=3)
    assert any("Quiet boards (3)" in b.text for b in _all_buttons(kb_en))
    monkeypatch.setattr(bot_main, "ENABLE_MULTILANG", True)
    kb_jp = bot_main.get_help_keyboard("boards", "b", "jp", quiet_count=3)
    assert any("静かな板 (3)" in b.text for b in _all_buttons(kb_jp))


@pytest.mark.asyncio
async def test_cmd_boards_and_help_callback_fold_flow(monkeypatch):
    monkeypatch.setattr(bot_main, "get_board_menu_counts", AsyncMock(return_value=LIVE_30D_COUNTS))

    msg = MagicMock(spec=types.Message)
    msg.bot = AsyncMock()
    msg.chat = MagicMock(id=5001)
    msg.delete = AsyncMock()

    with patch("banner_manager.send_banner_message", new_callable=AsyncMock) as mock_banner, \
         patch.object(bot_main, "_send_thread_info_if_applicable", new_callable=AsyncMock):
        await bot_main.cmd_boards(msg, board_id="b", stream="ru")

    assert mock_banner.await_count == 1
    kwargs = mock_banner.call_args.kwargs
    assert "<b>/b/</b>" in kwargs["caption"]
    assert "<b>/wh40k/</b>" not in kwargs["caption"]
    assert "help:boards_quiet" in [
        b.callback_data for b in _all_buttons(kwargs["reply_markup"])
    ]

    # Clicking "📁 Тихие доски" routes through process_help_menu
    cb = MagicMock(spec=types.CallbackQuery)
    cb.bot = AsyncMock()
    cb.data = "help:boards_quiet"
    cb.from_user = MagicMock(id=5001)
    cb.message = MagicMock()
    cb.message.photo = None
    cb.message.video = None
    cb.message.chat = MagicMock(id=5001)
    cb.message.edit_text = AsyncMock()
    cb.answer = AsyncMock()

    await bot_main.process_help_menu(cb, board_id="b", stream="ru")
    assert cb.message.edit_text.await_count == 1
    quiet_text = cb.message.edit_text.call_args.args[0]
    quiet_markup = cb.message.edit_text.call_args.kwargs["reply_markup"]
    assert "<b>/wh40k/</b>" in quiet_text
    assert "@tgach_tech_bot" in quiet_text
    assert "help:boards" in [b.callback_data for b in _all_buttons(quiet_markup)]


@pytest.mark.asyncio
async def test_daily_digest_candidate_ordering_and_dead_filtering(isolated_test_db, monkeypatch):
    db = isolated_test_db
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHATS", set())
    monkeypatch.setattr(daily_digest, "_FORBIDDEN_DIGEST_CHAT_TS", {})

    dead_id = next(iter(__import__("common.config", fromlist=["DEAD_ARCHIVE_CHANNEL_IDS"]).DEAD_ARCHIVE_CHANNEL_IDS))
    env_news = -100999000001
    env_best = -100999000002
    storage_ru = -100999000003
    archive_live = -100999000004
    shared_best = -100999000005

    monkeypatch.setenv("NEWS_CHANNEL_ID", str(env_news))
    monkeypatch.setenv("BEST_CHANNEL_ID", str(env_best))
    monkeypatch.setenv("NEWS_CHANNEL", str(dead_id))

    now_ts = time.time()
    await db.execute(
        """
        INSERT INTO ArchiveChannels (channel_id, role, status, title, priority, created_at, updated_at)
        VALUES (?, 'standby_private', 'active', 'DeadFake', 1, ?, ?)
        """,
        (dead_id, now_ts, now_ts),
    )
    await db.execute(
        """
        INSERT INTO ArchiveChannels (channel_id, role, status, title, priority, created_at, updated_at)
        VALUES (?, 'standby_private', 'active', 'LiveFake', 2, ?, ?)
        """,
        (archive_live, now_ts, now_ts),
    )

    attempted: list[int | str] = []

    async def _send(chat_id, text, parse_mode=None):
        attempted.append(chat_id)
        if chat_id != shared_best:
            raise TelegramBadRequest(
                method=SendMessage(chat_id=chat_id, text=text),
                message="Bad Request: chat not found",
            )
        return MagicMock(message_id=101)

    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=_send)

    with patch("common.config.STORAGE_CHANNELS", {"ru": storage_ru, "b": env_news, "public": dead_id, "main": 0}), \
         patch.object(shared_state, "BEST_CHANNEL_ID", shared_best), \
         patch.object(shared_state, "NEWS_CHANNEL_ID", 0, create=True):
        ok = await daily_digest.publish_daily_digest(bot, _make_digest_stats(), db=db)

    assert ok is True
    assert dead_id not in attempted
    assert 0 not in attempted
    # Prefer env_news/env_best/shared_best before storage_ru/archive_live
    assert attempted == [env_news, env_best, shared_best]
    # Duplicate env_news inside STORAGE_CHANNELS['b'] was sent only once
    assert attempted.count(env_news) == 1
