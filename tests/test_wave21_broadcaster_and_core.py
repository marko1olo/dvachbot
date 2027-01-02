# -*- coding: utf-8 -*-
"""Wave 21 tests: broadcaster banner realpath guard, (post_num, m_type) persist cooldown key,
and collage spool cleanup isolation.
"""
from __future__ import annotations

import os
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import broadcaster
import shared_state


def _make_broadcaster(board_id: str, bot_instance, content: dict, recipients=None) -> broadcaster.MessageBroadcaster:
    shared_state.board_data[board_id] = {
        "users": {"active": set(recipients or {1}), "banned": set()},
        "user_settings": {},
        "user_state": {},
    }
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot_instance,
        board_id=board_id,
        recipients=set(recipients or {1}),
        content=content,
    )
    mb = broadcaster.MessageBroadcaster(cfg)
    mb.users_settings = {}
    return mb


@pytest.mark.asyncio
async def test_banner_filename_disk_fallback_blocks_symlink_escape(tmp_path):
    """A symlink inside BANNERS_DIR pointing outside BANNERS_DIR must be rejected by realpath."""
    import banner_manager

    banners_dir = tmp_path / "banners"
    banners_dir.mkdir()
    outside_secret = tmp_path / "secret.jpg"
    outside_secret.write_bytes(b"TOP_SECRET_BYTES")

    symlink_path = banners_dir / "escape.jpg"
    try:
        os.symlink(outside_secret, symlink_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks unavailable in test environment: {exc}")

    bot = MagicMock()
    bot.token = "b_tok"
    bot.send_photo = AsyncMock()
    bot.send_message = AsyncMock()

    content = {
        "type": "photo",
        "post_num": 900001,
        "file_id": None,
        "banner_filename": "escape.jpg",
        "caption": "symlink escape test",
    }
    mb = _make_broadcaster("b", bot, content, recipients={42})
    with patch.object(banner_manager, "BANNERS_DIR", banners_dir):
        await mb._send_one(42, telegram_request_timeout_sec=10)
        disk_bytes = mb._invalidate_broken_banner_cache("bad_fid", "escape.jpg")

    bot.send_photo.assert_not_awaited()
    assert disk_bytes is None


@pytest.mark.asyncio
async def test_banner_filename_disk_fallback_reads_valid_file_and_blocks_traversal(tmp_path):
    """Valid banner inside BANNERS_DIR is read; '..' traversal is rejected in both paths."""
    import banner_manager

    banners_dir = tmp_path / "banners"
    banners_dir.mkdir()
    valid_bytes = b"\xff\xd8\xff\xe0" + b"\x11" * 32
    (banners_dir / "ok.jpg").write_bytes(valid_bytes)
    (tmp_path / "outside.jpg").write_bytes(b"OUTSIDE")

    bot = MagicMock()
    bot.token = "b_tok"
    bot.send_photo = AsyncMock(return_value=MagicMock(message_id=12, photo=[MagicMock(file_id="new_fid")]))
    bot.send_message = AsyncMock()

    mb = _make_broadcaster(
        "b",
        bot,
        {"type": "photo", "post_num": 900002, "file_id": None, "banner_filename": "ok.jpg", "caption": "hi"},
        recipients={42},
    )
    mb._record_healed_file_id = AsyncMock()
    with patch.object(banner_manager, "BANNERS_DIR", banners_dir):
        assert mb._invalidate_broken_banner_cache("dead_fid", "ok.jpg") == valid_bytes
        assert mb._invalidate_broken_banner_cache("dead_fid", "../outside.jpg") is None
        res = await mb._send_one(42, telegram_request_timeout_sec=10)

    assert res is not None
    bot.send_photo.assert_awaited_once()
    assert getattr(bot.send_photo.call_args.kwargs["photo"], "data", None) == valid_bytes


@pytest.mark.asyncio
async def test_persist_uploaded_single_file_id_cooldown_key_is_post_and_media_type(isolated_test_db):
    """Cooldown key must be (post_num, m_type) so different media types on the same post do not collide."""
    await isolated_test_db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', 0, ?, ?)",
        (900003, '{"type":"photo"}', 1798700000.0),
    )
    await isolated_test_db.commit()

    bot = MagicMock()
    bot.token = "b_tok"
    mb = _make_broadcaster("b", bot, {"type": "photo", "post_num": 900003}, recipients={1})
    mb._persist_file_id_cooldown_sec = 30.0

    # 1. Fail photo persistence -> sets cooldown for (900003, "photo") only
    fail_pool = AsyncMock(side_effect=sqlite3.OperationalError("database is locked"))
    with patch("common.db_pool.get_pool", fail_pool):
        await mb._persist_uploaded_single_file_id("photo_fid_1", media_type="photo")
        await mb._persist_uploaded_single_file_id("photo_fid_2", media_type="photo")
    assert fail_pool.await_count == 1
    assert (900003, "photo") in mb._persist_file_id_retry_after
    assert (900003, "document") not in mb._persist_file_id_retry_after

    # 2. Document persistence for the SAME post_num is NOT blocked by photo cooldown
    ok_pool = AsyncMock(return_value=isolated_test_db)
    with patch("common.db_pool.get_pool", ok_pool):
        await mb._persist_uploaded_single_file_id("doc_fid_1", media_type="document")
    assert ok_pool.await_count == 1
    assert "doc_fid_1" in mb._persisted_file_ids
    assert (900003, "photo") in mb._persist_file_id_retry_after

    # 3. After expiring (900003, "photo"), retry succeeds and clears that key
    mb._persist_file_id_retry_after[(900003, "photo")] = time.monotonic() - 1.0
    ok_pool_photo = AsyncMock(return_value=isolated_test_db)
    with patch("common.db_pool.get_pool", ok_pool_photo):
        await mb._persist_uploaded_single_file_id("photo_fid_1", media_type="photo")
    assert ok_pool_photo.await_count == 1
    assert "photo_fid_1" in mb._persisted_file_ids
    assert (900003, "photo") not in mb._persist_file_id_retry_after


@pytest.mark.asyncio
async def test_persist_uploaded_non_collage_document_keeps_collage_spool(isolated_test_db, tmp_path):
    """Persisting a regular document must NOT delete data/delivery_media/collage_{post_num}.png."""
    await isolated_test_db.execute(
        "INSERT INTO Posts (post_num, board_id, author_id, content, timestamp) VALUES (?, 'b', 0, ?, ?)",
        (900004, '{"type":"document"}', 1798700000.0),
    )
    await isolated_test_db.commit()

    spool_dir = tmp_path / "data" / "delivery_media"
    spool_dir.mkdir(parents=True)
    collage_file = spool_dir / "collage_900004.png"
    collage_file.write_bytes(b"PNG_DATA")

    bot = MagicMock()
    bot.token = "b_tok"
    mb = _make_broadcaster("b", bot, {"type": "document", "post_num": 900004, "is_collage": False}, recipients={1})
    old_cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        with patch("common.db_pool.get_pool", AsyncMock(return_value=isolated_test_db)):
            await mb._persist_uploaded_single_file_id("doc_fid_regular", media_type="document")
    finally:
        os.chdir(old_cwd)

    assert collage_file.is_file()
