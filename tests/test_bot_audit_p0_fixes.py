# -*- coding: utf-8 -*-
"""
Regression tests for P0/P1 bot audit fixes:
1. Gemini API key and URL query secret redaction + httpx/httpcore log silencing.
2. main.clean_ai_thinking import fix (fixes /roast and /summarize crashes).
3. main.graceful_shutdown suppresses harmless 'Polling is not started' RuntimeError.
4. MessageBroadcaster skips sticker/video_note delivery with missing/empty file_id.
5. banner_manager._init_banners uses os.scandir and optional stat_result cleanly.
6. Slots VIP burn_rake does not write phantom negative debit to UserTransactions.
7. Blackjack ledger strictly matches actual balance deltas on hit bust, double bust,
   dealer win, player win, push, and surrender (and deal VIP burn rake).
8. cmd_del avoids UnboundLocalError when post_num is None and silently blocks
   shadow-muted janitors.
"""

import logging
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

import banner_manager
import casino_engine
import main
import shared_state
from broadcaster import MessageBroadcaster
from common.database import (
    add_user_global_balance,
    get_user_global_balance,
    get_user_recent_transactions,
)
from common.secret_redaction import (
    _FILTER,
    SecretRedactionFilter,
    install_logging_redaction,
    redact_secrets,
)


@pytest.fixture(autouse=True)
def _reset_casino_state():
    casino_engine.active_bj_sessions.clear()
    casino_engine.active_roulette_sessions.clear()
    casino_engine.user_casino_last_action.clear()
    yield
    casino_engine.active_bj_sessions.clear()
    casino_engine.active_roulette_sessions.clear()
    casino_engine.user_casino_last_action.clear()


def test_gemini_key_and_url_query_redaction():
    fake_gemini_key = "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz0123456"
    raw_url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-3.5-flash:generateContent?key={fake_gemini_key}&alt=sse"
    )

    redacted_url = redact_secrets(raw_url)
    assert fake_gemini_key not in redacted_url
    assert "?key=<redacted>&alt=sse" in redacted_url

    standalone_redacted = redact_secrets(f"Bad key: {fake_gemini_key}")
    assert fake_gemini_key not in standalone_redacted
    assert "<api-token-redacted>" in standalone_redacted

    for param in ("api_key", "access_token"):
        sample = f"https://example.invalid/api?foo=1&{param}=super_secret_val_999&bar=2"
        out = redact_secrets(sample)
        assert "super_secret_val_999" not in out
        assert f"&{param}=<redacted>&bar=2" in out

    filt = SecretRedactionFilter()
    tuple_rec = logging.LogRecord(
        name="httpx",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg=f"HTTP Request: %s %s %d (inline={fake_gemini_key})",
        args=("POST", raw_url, 200),
        exc_info=None,
    )
    assert filt.filter(tuple_rec) is True
    formatted_tuple = tuple_rec.getMessage()
    assert fake_gemini_key not in formatted_tuple
    assert "?key=<redacted>&alt=sse" in formatted_tuple
    assert "POST" in formatted_tuple and "200" in formatted_tuple

    dict_rec = logging.LogRecord(
        name="httpx",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Request %(url)s status=%(code)d",
        args={"url": raw_url, "code": 429},
        exc_info=None,
    )
    assert filt.filter(dict_rec) is True
    formatted_dict = dict_rec.getMessage()
    assert fake_gemini_key not in formatted_dict
    assert "?key=<redacted>&alt=sse" in formatted_dict
    assert "status=429" in formatted_dict

    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    prev_httpx_level = httpx_logger.level
    prev_httpcore_level = httpcore_logger.level
    try:
        httpx_logger.setLevel(logging.INFO)
        httpcore_logger.setLevel(logging.INFO)
        install_logging_redaction()
        assert httpx_logger.level == logging.WARNING
        assert httpcore_logger.level == logging.WARNING
        assert _FILTER in httpx_logger.filters
        assert _FILTER in httpcore_logger.filters
    finally:
        httpx_logger.setLevel(prev_httpx_level)
        httpcore_logger.setLevel(prev_httpcore_level)


def test_main_clean_ai_thinking_importable():
    raw = "<think>internal scratchpad</think>\nClean reply"
    cleaned = main.clean_ai_thinking(raw)
    assert "internal scratchpad" not in cleaned
    assert "Clean reply" in cleaned


@pytest.mark.asyncio
async def test_graceful_shutdown_suppresses_polling_not_started():
    orig_main_flag = main.is_shutting_down
    orig_shared_flag = shared_state.is_shutting_down
    orig_event_set = main.shutdown_event.is_set()
    try:
        main.is_shutting_down = False
        shared_state.is_shutting_down = False
        main.shutdown_event.clear()
        with patch.object(
            main.dp, "stop_polling", AsyncMock(side_effect=RuntimeError("Polling is not started"))
        ), patch.object(main, "refund_all_pending_escrows", AsyncMock()), patch(
            "common.db_pool.wal_checkpoint_truncate", AsyncMock(return_value=True)
        ), patch.object(main.runtime_logger, "warning") as mock_rt_warn:
            if main.logger is not main.runtime_logger:
                with patch.object(main.logger, "warning") as mock_warn:
                    await main.graceful_shutdown([])
                    assert not any("Polling is not started" in str(c) for c in mock_warn.call_args_list)
            else:
                await main.graceful_shutdown([])
            assert not any("Polling is not started" in str(c) for c in mock_rt_warn.call_args_list)

        main.is_shutting_down = False
        shared_state.is_shutting_down = False
        main.shutdown_event.clear()
        with patch.object(
            main.dp, "stop_polling", AsyncMock(side_effect=RuntimeError("unexpected stop failure"))
        ), patch.object(main, "refund_all_pending_escrows", AsyncMock()), patch(
            "common.db_pool.wal_checkpoint_truncate", AsyncMock(return_value=True)
        ), patch.object(main.runtime_logger, "warning") as mock_rt_warn:
            if main.logger is not main.runtime_logger:
                with patch.object(main.logger, "warning") as mock_warn:
                    await main.graceful_shutdown([])
                    assert any("unexpected stop failure" in str(c) for c in mock_warn.call_args_list)
            else:
                await main.graceful_shutdown([])
            assert any("unexpected stop failure" in str(c) for c in mock_rt_warn.call_args_list)
    finally:
        main.is_shutting_down = orig_main_flag
        shared_state.is_shutting_down = orig_shared_flag
        if orig_event_set:
            main.shutdown_event.set()
        else:
            main.shutdown_event.clear()


@pytest.mark.asyncio
async def test_broadcaster_skips_missing_sticker_and_video_note_file_id():
    for media_type in ("sticker", "video_note"):
        for bad_fid in (None, "", "   "):
            bot = MagicMock()
            send_mock = AsyncMock(side_effect=AssertionError(f"send_{media_type} must not be called"))
            setattr(bot, f"send_{media_type}", send_mock)

            cfg = shared_state.BroadcastConfig(
                bot_instance=bot,
                board_id="b",
                recipients=[1001, 1002],
                content={"type": media_type, "file_id": bad_fid, "post_num": 42},
                reply_info=None,
                keyboard=None,
                verbose=False,
            )
            fake_b_data = {"users": {"banned": set(), "active": {1001, 1002}}, "user_settings": {}}
            with patch.dict("broadcaster.board_data", {"b": fake_b_data}, clear=False), patch(
                "broadcaster.runtime_logger.warning"
            ) as mock_warn:
                broadcaster = MessageBroadcaster(cfg)
                with patch.object(broadcaster, "_save_copies_to_db", AsyncMock()), patch.object(
                    broadcaster, "_remove_blocked_users", AsyncMock()
                ):
                    await broadcaster.broadcast()
                send_mock.assert_not_awaited()
                assert broadcaster.stats["errors"] == 2
                assert broadcaster.stats["success"] == 0
                assert mock_warn.call_count == 1
                assert "MISSING_MEDIA_FILE_ID" in str(mock_warn.call_args)


def test_banner_manager_scandir_init_and_stat_result_reuse():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_root = Path(tmpdir)
        banners_dir = tmp_root / "assets" / "banners"
        data_banners_dir = tmp_root / "data" / "banners"
        sub_dir = data_banners_dir / "nested"
        cache_file = tmp_root / "data" / "banners_cache.json"
        banners_dir.mkdir(parents=True)
        sub_dir.mkdir(parents=True)

        def _make_png(path: Path, size=(64, 64)):
            Image.new("RGB", size, (10, 20, 30)).save(path, format="PNG")

        primary_dup = banners_dir / "shared_banner.png"
        nested_dup = sub_dir / "shared_banner.png"
        unique_nested = sub_dir / "nested_only.png"
        quarantined = banners_dir / "bad_banner.png"
        _make_png(primary_dup)
        _make_png(nested_dup)
        _make_png(unique_nested)
        _make_png(quarantined)

        orig_banners = banner_manager.BANNERS_DIR
        orig_data = banner_manager.DATA_BANNERS_DIR
        orig_cache = banner_manager.CACHE_FILE
        orig_root = banner_manager.PROJECT_ROOT
        orig_paths = dict(banner_manager._BANNER_PATHS)
        orig_cats = {k: list(v) for k, v in banner_manager._CATEGORIZED_BANNERS.items()}
        orig_decks = {k: v.copy() for k, v in banner_manager._CATEGORY_DECKS.items()}
        orig_bcache = dict(banner_manager._BANNER_CACHE)
        orig_fname_cache = dict(banner_manager._CACHE_BY_FILENAME)
        orig_quarantined = set(banner_manager.QUARANTINED_BANNERS)
        try:
            banner_manager.PROJECT_ROOT = tmp_root
            banner_manager.BANNERS_DIR = banners_dir
            banner_manager.DATA_BANNERS_DIR = data_banners_dir
            banner_manager.CACHE_FILE = cache_file
            banner_manager.QUARANTINED_BANNERS.add("bad_banner.png")

            banner_manager._init_banners()

            assert banner_manager._CATEGORIZED_BANNERS["all"] == [
                "nested_only.png",
                "shared_banner.png",
            ]
            assert banner_manager._BANNER_PATHS["shared_banner.png"] == primary_dup
            assert banner_manager._BANNER_PATHS["nested_only.png"] == unique_nested
            assert "bad_banner.png" not in banner_manager._BANNER_PATHS

            st = os.stat(primary_dup)
            with patch("os.path.exists", side_effect=AssertionError("should skip exists()")), patch(
                "os.stat", side_effect=AssertionError("should skip os.stat()")
            ):
                ok, err = banner_manager.validate_banner_dimensions(str(primary_dup), stat_result=st)
            assert ok is True and err is None
        finally:
            banner_manager.PROJECT_ROOT = orig_root
            banner_manager.BANNERS_DIR = orig_banners
            banner_manager.DATA_BANNERS_DIR = orig_data
            banner_manager.CACHE_FILE = orig_cache
            banner_manager._BANNER_PATHS.clear()
            banner_manager._BANNER_PATHS.update(orig_paths)
            banner_manager._CATEGORIZED_BANNERS.clear()
            banner_manager._CATEGORIZED_BANNERS.update(orig_cats)
            banner_manager._CATEGORY_DECKS.clear()
            banner_manager._CATEGORY_DECKS.update(orig_decks)
            banner_manager._BANNER_CACHE.clear()
            banner_manager._BANNER_CACHE.update(orig_bcache)
            banner_manager._CACHE_BY_FILENAME.clear()
            banner_manager._CACHE_BY_FILENAME.update(orig_fname_cache)
            banner_manager.QUARANTINED_BANNERS.clear()
            banner_manager.QUARANTINED_BANNERS.update(orig_quarantined)


async def _tx_sum(db, user_id: int) -> float:
    txs = await get_user_recent_transactions(db, user_id, limit=50)
    return sum(t["amount"] for t in txs)


@pytest.mark.asyncio
async def test_slots_vip_burn_rake_no_phantom_ledger_debit(isolated_test_db):
    db = isolated_test_db
    user_id = 771001
    board_id = "b"
    initial_balance = 200_000
    bet = 60_000
    await add_user_global_balance(db, user_id, board_id, initial_balance)

    with patch("banner_manager.send_banner_message", AsyncMock()), patch(
        "casino_engine.check_casino_cooldown",
        return_value=casino_engine.CooldownResult(True, 0.0, ""),
    ), patch(
        "casino_engine.roll_slots",
        return_value=(("💀", "💀", "💀"), 0.0, "Три черепа"),
    ):
        await main._run_slots_spin(AsyncMock(), chat_id=123, user_id=user_id, board_id=board_id, bet=bet)

    final_balance = await get_user_global_balance(db, user_id)
    assert final_balance == initial_balance - bet

    txs = await get_user_recent_transactions(db, user_id, limit=50)
    assert all(t["category"] != "burn_rake" for t in txs)
    assert sum(t["amount"] for t in txs) == final_balance - initial_balance


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,bet,action,player_hand,dealer_hand,draw_cards",
    [
        ("dealer_win", 60_000, "stand", [("10", "♠️"), ("8", "♣️")], [("10", "♥️"), ("9", "♦️")], []),
        ("hit_bust", 500, "hit", [("10", "♠️"), ("7", "♣️")], [("9", "♥️"), ("6", "♦️")], [("K", "♦️")]),
        ("double_bust", 500, "double", [("10", "♠️"), ("6", "♣️")], [("9", "♥️"), ("6", "♦️")], [("K", "♦️")]),
        ("player_win", 500, "stand", [("10", "♠️"), ("10", "♣️")], [("10", "♥️"), ("7", "♦️")], []),
        ("push", 500, "stand", [("10", "♠️"), ("8", "♣️")], [("10", "♥️"), ("8", "♦️")], []),
        ("surrender", 500, "surrender", [("10", "♠️"), ("6", "♣️")], [("10", "♥️"), ("7", "♦️")], []),
    ],
)
async def test_blackjack_ledger_matches_balance_deltas(
    isolated_test_db, scenario, bet, action, player_hand, dealer_hand, draw_cards
):
    db = isolated_test_db
    user_id = 772000 + abs(hash(scenario)) % 1000
    board_id = "b"
    initial_balance = 200_000
    await add_user_global_balance(db, user_id, board_id, initial_balance)

    # create_deck().pop() draws in reverse order: player 2, dealer 2, then draw_cards
    deck_cards = list(reversed(draw_cards)) + [
        dealer_hand[1],
        dealer_hand[0],
        player_hand[1],
        player_hand[0],
    ]

    with patch("banner_manager.send_banner_message", AsyncMock()), patch(
        "casino_engine.check_casino_cooldown",
        return_value=casino_engine.CooldownResult(True, 0.0, ""),
    ), patch("casino_engine.create_deck", return_value=deck_cards):
        await main._start_blackjack_game(
            AsyncMock(), chat_id=123, user_id=user_id, board_id=board_id, bet=bet
        )

        cb = MagicMock()
        cb.from_user = SimpleNamespace(id=user_id)
        cb.data = f"cas:bj:{action}:{bet}"
        cb.bot = AsyncMock()
        cb.message = MagicMock()
        cb.message.chat = SimpleNamespace(id=123)
        cb.answer = AsyncMock()

        await main.cb_casino_handler(cb, board_id=board_id)

    final_balance = await get_user_global_balance(db, user_id)
    tx_total = await _tx_sum(db, user_id)
    txs = await get_user_recent_transactions(db, user_id, limit=50)
    assert all(t["category"] != "burn_rake" for t in txs)
    assert tx_total == pytest.approx(final_balance - initial_balance), (
        f"[{scenario}] ledger sum {tx_total} != balance delta {final_balance - initial_balance}; txs={txs}"
    )


@pytest.mark.asyncio
async def test_cmd_del_missing_post_num_no_unbound_local_and_shadowmuted_janitor_blocked(isolated_test_db):
    db = isolated_test_db
    janitor_id = 881001
    board_id = "b"
    now = time.time()
    active_items = {
        "janitor_until": now + 3600,
        "janitor_deletes_left": 2,
        "janitor_del_history": [],
        "last_janitor_del_ts": 0,
    }

    target_msg = MagicMock()
    target_msg.chat = SimpleNamespace(id=555)
    target_msg.message_id = 999
    target_msg.text = "untracked message"
    target_msg.caption = None
    target_msg.delete = AsyncMock()

    cmd_msg = MagicMock()
    cmd_msg.from_user = SimpleNamespace(id=janitor_id)
    cmd_msg.reply_to_message = target_msg
    cmd_msg.answer = AsyncMock()
    cmd_msg.delete = AsyncMock()
    cmd_msg.bot = AsyncMock()

    # 1. Missing post_num must NOT raise UnboundLocalError
    with patch.object(main, "is_admin", return_value=False), patch.object(
        main, "_get_user_active_items", AsyncMock(return_value=dict(active_items))
    ), patch.object(main, "get_post_info_by_copy", AsyncMock(return_value=None)), patch(
        "post_helpers.extract_post_num_from_message", return_value=None
    ), patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=False), patch(
        "common.database.is_shadow_muted", AsyncMock(return_value=False)
    ), patch.object(main, "log_global_event", AsyncMock()):
        await main.cmd_del(cmd_msg, board_id=board_id, stream="ru")

    # 2. Shadow-muted janitor must be silently blocked before touching target_msg
    target_msg.delete.reset_mock()
    cmd_msg.delete.reset_mock()
    cmd_msg.answer.reset_mock()
    with patch.object(main, "is_admin", return_value=False), patch.object(
        main, "_get_user_active_items", AsyncMock(return_value=dict(active_items))
    ), patch("common.spam_filter.is_user_in_memory_shadow_muted", return_value=True), patch.object(
        main, "delete_single_post", AsyncMock()
    ) as mock_delete_post:
        await main.cmd_del(cmd_msg, board_id=board_id, stream="ru")
        cmd_msg.delete.assert_awaited_once()
        cmd_msg.answer.assert_not_awaited()
        target_msg.delete.assert_not_awaited()
        mock_delete_post.assert_not_awaited()
