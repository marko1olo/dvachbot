# -*- coding: utf-8 -*-
"""Integration tests for post-number-free anime collages and delivery routing."""
from __future__ import annotations

import asyncio
import datetime as real_dt
import io
import json
import time
from datetime import timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

import broadcaster
import delivery_manager
import main
import shared_state
from common.db_pool import get_pool
from common.database import create_post


def _make_tiny_image_bytes(color: tuple[int, int, int], size: tuple[int, int] = (240, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


async def _seed_boards(board_ids: tuple[str, ...] = ("b", "thread")) -> None:
    db = await get_pool()
    for b_id in board_ids:
        await db.execute(
            "INSERT OR IGNORE INTO Boards (board_id, name) VALUES (?, ?)",
            (b_id, f"/{b_id}/"),
        )
    await db.commit()


# =============================================================================
# 1. _spawn_anime_pack_collage gates, post_num=None payload, no DB post row
# =============================================================================


@pytest.mark.asyncio
async def test_spawn_anime_pack_collage_gates_and_enqueues_postless_document(isolated_test_db):
    await _seed_boards(("b",))
    parent_pnum = await create_post(
        author_id=4242,
        board_id="b",
        content={"type": "media_group", "text": "pack", "media": [{"type": "photo", "file_id": "AgAC_p1"}]},
        timestamp=time.time(),
    )
    assert isinstance(parent_pnum, int) and parent_pnum > 0

    old_b = shared_state.board_data.pop("b", None) if "b" in shared_state.board_data else None
    old_del = set(shared_state.posts_pending_deletion)
    shared_state.posts_pending_deletion.discard(parent_pnum)
    shared_state.board_data["b"] = {
        "users": {"active": {4242, 5001, 5002}, "banned": {5002}},
        "user_settings": {},
        "user_state": {},
    }

    bot = MagicMock()
    blobs = [
        _make_tiny_image_bytes((220, 90, 120), (240, 180)),
        _make_tiny_image_bytes((80, 150, 230), (180, 240)),
        _make_tiny_image_bytes((110, 210, 140), (220, 220)),
    ]
    enqueued: list[tuple[str, dict]] = []

    async def _fake_enqueue(board_id: str, item: dict):
        enqueued.append((board_id, item))

    try:
        with patch.object(main, "enqueue_board_message", side_effect=_fake_enqueue):
            # Gate 1: < 3 photos never produces a collage
            assert (
                await main._spawn_anime_pack_collage(
                    bot=bot,
                    board_id="b",
                    user_id=4242,
                    photo_blobs=blobs[:2],
                    reply_to_post=parent_pnum,
                )
                is False
            )
            # Gate 2: non-positive parent post never produces a collage
            assert (
                await main._spawn_anime_pack_collage(
                    bot=bot,
                    board_id="b",
                    user_id=4242,
                    photo_blobs=blobs,
                    reply_to_post=0,
                )
                is False
            )
            # Gate 3: post pending deletion never produces a collage
            shared_state.posts_pending_deletion.add(parent_pnum)
            assert (
                await main._spawn_anime_pack_collage(
                    bot=bot,
                    board_id="b",
                    user_id=4242,
                    photo_blobs=blobs,
                    reply_to_post=parent_pnum,
                )
                is False
            )
            shared_state.posts_pending_deletion.discard(parent_pnum)

            # Happy path: >=3 photos builds real Zero-Crop collage & enqueues with post_num=None
            ok = await main._spawn_anime_pack_collage(
                bot=bot,
                board_id="b",
                user_id=4242,
                photo_blobs=blobs,
                reply_to_post=parent_pnum,
                stream="ru",
                is_nsfw=True,
                category_tag="fap",
            )
            assert ok is True
    finally:
        if old_b is not None:
            shared_state.board_data["b"] = old_b
        else:
            shared_state.board_data.pop("b", None)
        shared_state.posts_pending_deletion.clear()
        shared_state.posts_pending_deletion.update(old_del)

    assert len(enqueued) == 1
    b_out, item = enqueued[0]
    assert b_out == "b"
    assert item["post_num"] is None
    assert item["delivery_phase"] == "full"
    # Active users + requester minus banned users
    assert item["recipients"] == {4242, 5001}
    content = item["content"]
    assert content["type"] == "document"
    assert content["is_collage"] is True
    assert content["skip_post_header"] is True
    assert content["collage_parent_post"] == parent_pnum
    assert content["is_nsfw"] is True
    assert content["is_censored"] is True
    assert content["is_sage"] is True
    assert content["archive_skip"] is True
    assert content["archive_allowed"] is False
    assert isinstance(content["image_bytes"], (bytes, bytearray)) and len(content["image_bytes"]) > 0
    assert "HD-коллаж" in content["caption"]

    # Confirm no standalone collage row was inserted into Posts
    db = await get_pool()
    async with db.execute("SELECT COUNT(*) FROM Posts WHERE board_id = 'b'") as cur:
        row = await cur.fetchone()
    assert row[0] == 1


# =============================================================================
# 2. _extract_nocollage_flag, URL boundary in RE_ANIME_STACK, and /art routing
# =============================================================================


def test_nocollage_flag_url_boundaries_and_art_not_stolen_by_banners():
    cleaned, no_col = main._extract_nocollage_flag("/fap 5 nocollage cute pack")
    assert no_col is True
    assert "nocollage" not in cleaned.lower()
    assert "cute pack" in cleaned

    cleaned_ru, no_col_ru = main._extract_nocollage_flag("/neko 4 без коллажа вечер")
    assert no_col_ru is True
    assert "коллажа" not in cleaned_ru.lower()
    assert "вечер" in cleaned_ru

    cleaned_plain, no_col_plain = main._extract_nocollage_flag("/yuri 5 pure caption")
    assert no_col_plain is False
    assert cleaned_plain == "/yuri 5 pure caption"

    # URL paths must NOT trigger stacked anime commands
    assert main.RE_ANIME_STACK.search("https://example.com/neko") is None
    assert main.RE_ANIME_STACK.search("http://site.org/fap/5") is None
    assert main.RE_ANIME_STACK.search("/art 5") is not None
    assert main.RE_ANIME_STACK.search("/арт 3") is not None

    # /art and /арт must belong to StackedAnimeHandler, not cmd_banners
    banner_cmds: set[str] = set()
    for handler in main.dp.message.handlers:
        if handler.callback is main.cmd_banners:
            for flt in handler.filters:
                cmds = getattr(flt.callback, "commands", None)
                if cmds:
                    banner_cmds.update(str(c).lower() for c in cmds)
    assert "banner" in banner_cmds
    assert "art" not in banner_cmds
    assert "арт" not in banner_cmds


# =============================================================================
# 3. delivery_manager: collage post_num=None ordering & pending deletion gate
# =============================================================================


@pytest.mark.asyncio
async def test_delivery_ordering_and_process_for_postless_collage():
    parent_item = {
        "post_num": 100,
        "board_id": "b",
        "delivery_phase": "full",
        "recipients": {1},
        "content": {"type": "media_group", "media": [{"type": "photo", "file_id": "Ag1"}]},
        "enqueued_at": 200.0,
    }
    collage_item = {
        "post_num": None,
        "board_id": "b",
        "delivery_phase": "full",
        "recipients": {1},
        "content": {"type": "document", "is_collage": True, "collage_parent_post": 100, "image_bytes": b"123"},
        "enqueued_at": 150.0,  # earlier timestamp, still must sort AFTER positive post_num!
    }
    assert delivery_manager._delivery_sort_key(parent_item, 1) < delivery_manager._delivery_sort_key(collage_item, 0)

    old_q = delivery_manager.message_queues.get("b")
    old_b = shared_state.board_data.pop("b", None) if "b" in shared_state.board_data else None
    old_del = set(shared_state.posts_pending_deletion)
    delivery_manager.message_queues["b"] = asyncio.Queue()
    shared_state.board_data["b"] = {
        "users": {"banned": set(), "active": {1, 2}},
        "user_settings": {},
        "user_state": {},
    }
    delivery_manager.cumulative_post_metrics.clear()

    dispatched: list[tuple[object, object]] = []

    async def _fake_send(cfg):
        dispatched.append((cfg.content.get("post_num"), cfg.content.get("collage_parent_post")))
        res = MagicMock()
        res.__len__.return_value = len(cfg.recipients)
        res.remaining_recipients = set()
        res.interrupted_reason = None
        res.stats = {"success": len(cfg.recipients)}
        return res

    try:
        # Case A: parent in posts_pending_deletion -> skipped before broadcast
        shared_state.posts_pending_deletion.add(7002)
        deleted_task = delivery_manager.MessageDeliveryTask(
            "Worker-b",
            "b",
            MagicMock(),
            delivery_manager.message_queues["b"],
            {
                "post_num": None,
                "board_id": "b",
                "delivery_phase": "full",
                "recipients": {1},
                "content": {
                    "type": "document",
                    "is_collage": True,
                    "collage_parent_post": 7002,
                    "skip_post_header": True,
                    "image_bytes": b"raw",
                },
                "enqueued_at": 100.0,
            },
        )
        with patch("delivery_manager.send_message_to_users", side_effect=_fake_send):
            await deleted_task.process()
        assert dispatched == []

        # Case B: active parent -> delivered cleanly with metric key "collage:7002"
        shared_state.posts_pending_deletion.discard(7002)
        active_task = delivery_manager.MessageDeliveryTask(
            "Worker-b",
            "b",
            MagicMock(),
            delivery_manager.message_queues["b"],
            {
                "post_num": None,
                "board_id": "b",
                "delivery_phase": "full",
                "recipients": {1, 2},
                "content": {
                    "type": "document",
                    "is_collage": True,
                    "collage_parent_post": 7002,
                    "skip_post_header": True,
                    "image_bytes": b"raw",
                },
                "enqueued_at": 100.0,
            },
        )
        with patch("delivery_manager.send_message_to_users", side_effect=_fake_send):
            await active_task.process()
        assert dispatched == [(None, 7002)]
        assert ("b", "collage:7002") not in delivery_manager.cumulative_post_metrics
    finally:
        if old_q is not None:
            delivery_manager.message_queues["b"] = old_q
        if old_b is not None:
            shared_state.board_data["b"] = old_b
        else:
            shared_state.board_data.pop("b", None)
        shared_state.posts_pending_deletion.clear()
        shared_state.posts_pending_deletion.update(old_del)


# =============================================================================
# 4. broadcaster: skip_post_header, keyboard, reply line, nested DB persistence
# =============================================================================


@pytest.mark.asyncio
async def test_broadcaster_postless_collage_header_keyboard_and_nested_db(isolated_test_db):
    await _seed_boards(("b",))
    parent_pnum = await create_post(
        author_id=8801,
        board_id="b",
        content={
            "type": "media_group",
            "text": "Anime x3 pack",
            "media": [{"type": "photo", "file_id": "AgAC_orig_1"}],
        },
        timestamp=time.time(),
    )

    cfg = shared_state.BroadcastConfig(
        bot_instance=MagicMock(id=999),
        board_id="b",
        recipients={8801},
        content={
            "type": "document",
            "filename": f"tgach_b_{parent_pnum}.jpg",
            "mime_type": "image/jpeg",
            "header": "Пост №999999",
            "caption": "🎨 HD-коллаж",
            "is_collage": True,
            "skip_post_header": True,
            "collage_parent_post": parent_pnum,
            "is_nsfw": True,
        },
        reply_info={},
    )
    bc = broadcaster.MessageBroadcaster(cfg)
    assert bc.post_num is None
    assert bc.base_header_text == ""
    assert bc.base_head_html == ""
    assert broadcaster._format_reply_line(cfg.content, 8801, None, None) is None

    kb = bc._build_collage_download_keyboard()
    assert kb is not None
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    assert any(btn.callback_data == f"dl_collage:{parent_pnum}" for btn in buttons)

    await bc._persist_uploaded_preview_file_id("AgAC_prev_test")
    await bc._persist_uploaded_single_file_id("BQAC_doc_test", media_type="document")

    db = await get_pool()
    async with db.execute("SELECT content FROM Posts WHERE post_num = ?", (parent_pnum,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    stored = json.loads(row[0])
    assert stored["media"] == [{"type": "photo", "file_id": "AgAC_orig_1"}]
    assert stored["collage"]["is_collage"] is True
    assert stored["collage"]["preview_file_id"] == "AgAC_prev_test"
    assert stored["collage"]["file_id"] == "BQAC_doc_test"


# =============================================================================
# 5. periodic_economy_broadcast isolates per-board content dicts & post_nums
# =============================================================================


@pytest.mark.asyncio
async def test_periodic_economy_broadcast_isolates_board_content_dicts(isolated_test_db):
    await _seed_boards(("b", "thread"))
    now_ts = time.time()
    for b_id in ("b", "thread"):
        for idx in range(62):
            await create_post(
                author_id=7000 + idx,
                board_id=b_id,
                content={"type": "text", "text": f"activity {b_id} {idx}"},
                timestamp=now_ts - 10,
            )

    class _FixedDt(real_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return real_dt.datetime(2027, 1, 2, 9, 59, 50, tzinfo=tz or timezone.utc)

    old_b = shared_state.board_data.get("b")
    old_th = shared_state.board_data.get("thread")
    shared_state.board_data["b"] = {"users": {"active": {101}, "banned": set()}, "user_settings": {}, "user_state": {}}
    shared_state.board_data["thread"] = {"users": {"active": {202}, "banned": set()}, "user_settings": {}, "user_state": {}}

    sleeps = 0
    enqueued_by_board: dict[str, dict] = {}

    async def _sleep_once_then_cancel(_sec):
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 2:
            raise asyncio.CancelledError

    async def _capture_enqueue(board_id: str, item: dict):
        enqueued_by_board[board_id] = item

    bot_b = SimpleNamespace(id=11)
    bot_t = SimpleNamespace(id=22)

    try:
        with (
            patch("datetime.datetime", _FixedDt),
            patch("asyncio.sleep", side_effect=_sleep_once_then_cancel),
            patch.object(main, "GLOBAL_BOTS", {"b": bot_b, "thread": bot_t}),
            patch.object(main, "enqueue_board_message", side_effect=_capture_enqueue),
            patch("banner_manager.get_banner_delivery_payload_async", AsyncMock(return_value=("wallet.png", None, b"PNG"))),
            patch("banner_manager.is_video_banner", return_value=False),
        ):
            with pytest.raises(asyncio.CancelledError):
                await main.periodic_economy_broadcast()
    finally:
        if old_b is not None:
            shared_state.board_data["b"] = old_b
        else:
            shared_state.board_data.pop("b", None)
        if old_th is not None:
            shared_state.board_data["thread"] = old_th
        else:
            shared_state.board_data.pop("thread", None)

    assert set(enqueued_by_board.keys()) == {"b", "thread"}
    b_item = enqueued_by_board["b"]
    t_item = enqueued_by_board["thread"]
    assert b_item["post_num"] != t_item["post_num"]
    assert b_item["content"] is not t_item["content"]
    assert b_item["content"]["board_id"] == "b"
    assert t_item["content"]["board_id"] == "thread"
    assert b_item["content"]["header"] != t_item["content"]["header"]


# =============================================================================
# 6. CollageCopies isolation, /del + /redact cleanup, preview_bytes, dl_collage
# =============================================================================


@pytest.mark.asyncio
async def test_collage_copies_isolated_from_post_copies_and_deleted_with_parent(isolated_test_db):
    import post_helpers
    from common.database import (
        add_post_copies,
        get_collage_copies,
        get_post_copies,
        get_post_info_by_copy,
    )

    await _seed_boards(("b",))
    parent_pnum = await create_post(
        author_id=9101,
        board_id="b",
        content={"type": "media_group", "media": [{"type": "photo", "file_id": "AgAC_m1"}]},
        timestamp=time.time(),
    )
    assert parent_pnum is not None

    old_msg_store = shared_state.messages_storage.get(parent_pnum)
    old_p2m = shared_state.post_to_messages.get(parent_pnum)
    old_c2m = shared_state.collage_to_messages.get(parent_pnum)
    shared_state.messages_storage[parent_pnum] = {
        "author_id": 9101,
        "board_id": "b",
        "timestamp": real_dt.datetime.now(timezone.utc),
        "content": {"type": "media_group", "media": [{"type": "photo", "file_id": "AgAC_m1"}]},
    }
    shared_state.post_to_messages[parent_pnum] = {9101: 1111, 9102: 2222}
    shared_state.message_to_post[(9101, 1111)] = parent_pnum
    shared_state.message_to_post[(9102, 2222)] = parent_pnum
    await add_post_copies(parent_pnum, [(9101, 1111), (9102, 2222)])

    cfg = shared_state.BroadcastConfig(
        bot_instance=MagicMock(id=999),
        board_id="b",
        recipients={9101, 9102},
        content={
            "type": "document",
            "filename": f"tgach_b_{parent_pnum}.jpg",
            "mime_type": "image/jpeg",
            "is_collage": True,
            "skip_post_header": True,
            "collage_parent_post": parent_pnum,
            "is_nsfw": True,
            "preview_bytes": b"preencoded_prev",
        },
        reply_info={},
    )
    bc = broadcaster.MessageBroadcaster(cfg)

    # _prepare_nsfw_collage_preview reuses preview_bytes without calling PIL re-encode
    with patch.object(broadcaster, "_build_collage_preview_jpeg_sync", side_effect=AssertionError("should not re-encode")):
        pfid, pbytes = await bc._prepare_nsfw_collage_preview(dict(cfg.content), None, force_rebuild=False)
    assert pfid is None
    assert pbytes == b"preencoded_prev"

    # _persist_uploaded_single_file_id indexes attached collage document in PostFiles too
    await bc._persist_uploaded_single_file_id("BQAC_idx_col", media_type="document")
    db = await get_pool()
    async with db.execute(
        "SELECT file_type FROM PostFiles WHERE post_num = ? AND original_file_id = ?",
        (parent_pnum, "BQAC_idx_col"),
    ) as cur:
        pf_row = await cur.fetchone()
    assert pf_row is not None and pf_row[0] == "document"

    # _save_copies_to_db writes CollageCopies/collage_to_messages, NOT PostCopies/post_to_messages
    bc.all_results = [(9101, SimpleNamespace(message_id=3333)), (9102, SimpleNamespace(message_id=4444))]
    await bc._save_copies_to_db()
    assert dict(shared_state.post_to_messages[parent_pnum]) == {9101: 1111, 9102: 2222}
    assert dict(shared_state.collage_to_messages[parent_pnum]) == {9101: 3333, 9102: 4444}
    assert sorted(await get_post_copies(parent_pnum)) == [(9101, 1111), (9102, 2222)]
    assert sorted(await get_collage_copies(parent_pnum)) == [(9101, 3333), (9102, 4444)]
    assert await get_post_info_by_copy(9102, 4444) == (parent_pnum, 9101)

    # purge_deleted_post_from_delivery_queues removes queued post_num=None collage matching collage_parent_post
    old_q = delivery_manager.message_queues.get("b")
    delivery_manager.message_queues["b"] = asyncio.Queue()
    await delivery_manager.message_queues["b"].put({
        "post_num": None,
        "board_id": "b",
        "recipients": {9102},
        "content": {"is_collage": True, "collage_parent_post": parent_pnum},
    })
    assert delivery_manager.purge_deleted_post_from_delivery_queues(parent_pnum, "b") == 1
    if old_q is not None:
        delivery_manager.message_queues["b"] = old_q

    # delete_single_post deletes BOTH parent pack AND collage DM messages
    bot_del = AsyncMock()
    bot_del.delete_message = AsyncMock()
    with patch.object(post_helpers, "delete_messages_background", AsyncMock(return_value=4)) as mock_bg_del:
        await post_helpers.delete_single_post(parent_pnum, bot_del)
    deleted_pairs = set(mock_bg_del.call_args.args[0])
    assert {(9101, 1111), (9102, 2222), (9101, 3333), (9102, 4444)} <= deleted_pairs
    assert await get_collage_copies(parent_pnum) == []
    shared_state.posts_pending_deletion.discard(parent_pnum)
    if old_msg_store is not None:
        shared_state.messages_storage[parent_pnum] = old_msg_store
    if old_p2m is not None:
        shared_state.post_to_messages[parent_pnum] = old_p2m
    if old_c2m is not None:
        shared_state.collage_to_messages[parent_pnum] = old_c2m


@pytest.mark.asyncio
async def test_dl_collage_cross_bot_pool_and_cmd_redact_on_captionless_pack(isolated_test_db):
    from common.database import add_collage_copies, add_post_copies, get_collage_copies

    await _seed_boards(("b",))
    parent_pnum = await create_post(
        author_id=9201,
        board_id="b",
        content={
            "type": "media_group",
            "media": [{"type": "photo", "file_id": "AgAC_orig"}],
            "collage": {
                "type": "document",
                "file_id": "BQAC_other_bot_fid",
                "filename": "tgach_b_pack.jpg",
                "is_collage": True,
                "is_nsfw": True,
            },
        },
        timestamp=time.time(),
    )
    assert parent_pnum is not None
    await add_post_copies(parent_pnum, [(9201, 5101)])
    await add_collage_copies(parent_pnum, [(9201, 5102), (9202, 5103)])

    old_b = shared_state.board_data.get("b")
    shared_state.board_data["b"] = {"users": {"active": {9201, 9202}, "banned": set()}, "user_settings": {}, "user_state": {}}
    shared_state.messages_storage[parent_pnum] = {
        "author_id": 9201,
        "board_id": "b",
        "timestamp": real_dt.datetime.now(timezone.utc),
        "content": {
            "type": "media_group",
            "media": [{"type": "photo", "file_id": "AgAC_orig"}],
            "collage": {
                "type": "document",
                "file_id": "BQAC_other_bot_fid",
                "filename": "tgach_b_pack.jpg",
                "is_collage": True,
                "is_nsfw": True,
            },
        },
    }
    shared_state.collage_to_messages[parent_pnum] = {9201: 5102, 9202: 5103}
    shared_state.message_to_post[(9201, 5101)] = parent_pnum
    shared_state.message_to_post[(9201, 5102)] = parent_pnum

    cb = MagicMock()
    cb.from_user = SimpleNamespace(id=9202)
    cb.data = f"dl_collage:{parent_pnum}"
    cb.answer = AsyncMock()
    cb.bot = AsyncMock(id=222)
    cb.bot.send_document = AsyncMock(return_value=SimpleNamespace(document=SimpleNamespace(file_id="BQAC_cur_bot", thumbnail=None)))
    cb.message = MagicMock(chat=SimpleNamespace(id=9202), message_id=5103)

    try:
        main._COLLAGE_DL_COOLDOWNS.clear()
        with (
            patch("common.database.get_file_mirrors", AsyncMock(return_value={})),
            patch("common.database.get_file_owner_id", AsyncMock(return_value=111)),
            patch("common.bot_pool.global_bot_pool.download_media_bytes_with_pool", AsyncMock(return_value=b"JPEG_HD_BYTES")) as mock_dl_pool,
            patch.object(main, "spawn_task", side_effect=lambda c, **kw: c.close() if hasattr(c, "close") else None),
        ):
            await main.handle_download_collage_callback(cb, board_id="b", stream="ru")
        mock_dl_pool.assert_awaited_once()
        cb.bot.send_document.assert_awaited_once()

        # Now author redacts by replying directly to collage message (5102); must wipe CollageCopies + block dl_collage
        redact_msg = MagicMock()
        redact_msg.from_user = SimpleNamespace(id=9201)
        redact_msg.chat = SimpleNamespace(id=9201, type="private")
        redact_msg.reply_to_message = SimpleNamespace(
            message_id=5102,
            chat=SimpleNamespace(id=9201, type="private"),
            from_user=SimpleNamespace(id=222, is_bot=True),
            forward_from=None,
            forward_origin=None,
            text=None,
            caption=None,
        )
        redact_msg.delete = AsyncMock()
        redact_msg.answer = AsyncMock(return_value=AsyncMock(delete=AsyncMock()))
        redact_msg.bot = AsyncMock()
        redact_msg.bot.edit_message_text = AsyncMock()
        redact_msg.bot.delete_message = AsyncMock()

        with (
            patch.object(main, "GLOBAL_BOTS", {"b": redact_msg.bot}),
            patch("asyncio.sleep", AsyncMock()),
        ):
            await main.cmd_redact(redact_msg, board_id="b", stream="ru")

        assert await get_collage_copies(parent_pnum) == []
        assert redact_msg.bot.delete_message.await_count == 2

        main._COLLAGE_DL_COOLDOWNS.clear()
        cb2 = MagicMock()
        cb2.from_user = SimpleNamespace(id=9202)
        cb2.data = f"dl_collage:{parent_pnum}"
        cb2.answer = AsyncMock()
        cb2.bot = AsyncMock(id=222)
        cb2.message = MagicMock(chat=SimpleNamespace(id=9202), message_id=5103)
        await main.handle_download_collage_callback(cb2, board_id="b", stream="ru")
        cb2.answer.assert_awaited_once()
        assert cb2.answer.call_args.kwargs.get("show_alert") is True
    finally:
        if old_b is not None:
            shared_state.board_data["b"] = old_b
        else:
            shared_state.board_data.pop("b", None)
        shared_state.messages_storage.pop(parent_pnum, None)
        shared_state.collage_to_messages.pop(parent_pnum, None)


@pytest.mark.asyncio
async def test_menu_threads_guard_shadow_cooldown_and_multi_album_sfw_flag():
    # 1. menu_threads on non-thread board (/b/) must show alert, never crash on SafeMessageProxy.delete()
    cb = MagicMock()
    cb.data = "menu_threads"
    cb.from_user = SimpleNamespace(id=9301)
    cb.message = MagicMock(chat=SimpleNamespace(id=9301, type="private"))
    cb.answer = AsyncMock()
    state = AsyncMock()
    await main.handle_quick_menu_click(cb, state, board_id="b", stream="ru")
    assert any(call.kwargs.get("show_alert") is True for call in cb.answer.call_args_list)

    # 2. Shadow-muted user must NOT call/burn check_anime_cmd_cooldown, and >10 SFW (/art 15) must stay non-NSFW
    old_b = shared_state.board_data.get("b")
    shared_state.board_data["b"] = {
        "users": {"active": {9302, 9303}, "banned": set()},
        "mutes": {},
        "shadow_mutes": {9302: real_dt.datetime.now(timezone.utc) + real_dt.timedelta(hours=1)},
        "user_settings": {},
        "user_state": {},
        "last_anime_cmd_time": 0,
    }
    try:
        msg_sm = MagicMock()
        msg_sm.from_user = SimpleNamespace(id=9302)
        msg_sm.chat = SimpleNamespace(id=9302, type="private")
        msg_sm.delete = AsyncMock()
        msg_sm.bot = AsyncMock()
        msg_sm.bot.send_message = AsyncMock(return_value=AsyncMock(delete=AsyncMock()))

        with (
            patch.object(main, "check_anime_cmd_cooldown", AsyncMock(return_value=True)) as mock_cd,
            patch.object(main, "_collect_stacked_anime_downloads", AsyncMock(return_value=[(b"\xff\xd8\xff\xe0x", "photo", "jpg")])),
            patch.object(main, "_publish_anime_post", AsyncMock(return_value=0)),
            patch("random.random", return_value=0.99),
        ):
            await main._process_stacked_anime_command(
                msg_sm, "b", [AsyncMock(return_value="https://example.com/a.jpg")], "", "ru", is_nsfw_hint=False
            )
        mock_cd.assert_not_awaited()

        msg_sfw = MagicMock()
        msg_sfw.from_user = SimpleNamespace(id=9303)
        msg_sfw.chat = SimpleNamespace(id=9303, type="private")
        msg_sfw.delete = AsyncMock()
        msg_sfw.bot = AsyncMock()
        msg_sfw.bot.send_message = AsyncMock(return_value=AsyncMock(delete=AsyncMock()))
        downloads_12 = [(b"\xff\xd8\xff\xe0img_" + bytes([i]), "photo", "jpg") for i in range(12)]
        published: list[dict] = []

        async def _cap_publish(_m, _b, _u, content, _s, _n, **_kw):
            published.append(dict(content))
            return 800000 + len(published)

        with (
            patch.object(main, "check_anime_cmd_cooldown", AsyncMock(return_value=True)),
            patch("common.database.is_shadow_muted", AsyncMock(return_value=False)),
            patch.object(main, "_collect_stacked_anime_downloads", AsyncMock(return_value=downloads_12)),
            patch.object(main, "_publish_anime_post", side_effect=_cap_publish),
            patch.object(main, "update_image_spam_tracker"),
            patch("random.random", return_value=0.99),
            patch("main.spawn_task", side_effect=lambda c, **kw: c.close() if hasattr(c, "close") else None),
        ):
            await main._process_stacked_anime_command(
                msg_sfw,
                "b",
                [AsyncMock(return_value="https://example.com/a.jpg")] * 12,
                "",
                "ru",
                is_loli=False,
                is_nsfw_hint=False,
            )
        assert len(published) == 2
        assert "is_nsfw" not in published[0]
        assert "is_nsfw" not in published[1]
    finally:
        if old_b is not None:
            shared_state.board_data["b"] = old_b
        else:
            shared_state.board_data.pop("b", None)

    # 3. Verify darknet docs + 10-20% 18hub rates + DEANON 180s
    import help_text
    for pages in (help_text.HELP_HUB_PAGES_RU, help_text.HELP_HUB_PAGES_EN, help_text.HELP_HUB_PAGES_JP):
        assert "fake_passport" in pages["darknet"]
        assert "lawyer" in pages["darknet"]
    assert "10–20%" in main.build_18hub_menu("b", lang="en")[0]
    assert "10〜20%" in main.build_18hub_menu("b", lang="jp")[0]


def test_delivery_sort_key_places_collage_before_newer_posts():
    parent_100 = {"post_num": 100, "enqueued_at": 100.0, "content": {"type": "media_group"}}
    collage_100 = {
        "post_num": None,
        "enqueued_at": 105.0,
        "content": {"type": "document", "is_collage": True, "collage_parent_post": 100},
    }
    newer_101 = {"post_num": 101, "enqueued_at": 102.0, "content": {"type": "text"}}
    assert (
        delivery_manager._delivery_sort_key(parent_100, 0)
        < delivery_manager._delivery_sort_key(collage_100, 2)
        < delivery_manager._delivery_sort_key(newer_101, 1)
    )


@pytest.mark.asyncio
async def test_broadcaster_collage_singleflight_uploads_once_across_concurrent_users(isolated_test_db):
    await _seed_boards(("b",))
    parent_pnum = await create_post(
        author_id=9401,
        board_id="b",
        content={"type": "media_group", "media": [{"type": "photo", "file_id": "AgAC_m"}]},
        timestamp=time.time(),
    )
    assert parent_pnum is not None
    bot = MagicMock(id=999)
    doc_uploads = 0
    prev_uploads = 0

    async def _fake_send_photo(**kwargs):
        nonlocal prev_uploads
        if not isinstance(kwargs.get("photo"), str):
            prev_uploads += 1
            await asyncio.sleep(0.02)
            return SimpleNamespace(message_id=100 + prev_uploads, photo=[SimpleNamespace(file_id="AgAC_prev_once")])
        return SimpleNamespace(message_id=200, photo=[SimpleNamespace(file_id=kwargs["photo"])])

    async def _fake_send_document(**kwargs):
        nonlocal doc_uploads
        if not isinstance(kwargs.get("document"), str):
            doc_uploads += 1
            await asyncio.sleep(0.02)
            return SimpleNamespace(
                message_id=300 + doc_uploads,
                document=SimpleNamespace(file_id="BQAC_doc_once", thumbnail=None),
            )
        return SimpleNamespace(
            message_id=400,
            document=SimpleNamespace(file_id=kwargs["document"], thumbnail=None),
        )

    bot.send_photo = AsyncMock(side_effect=_fake_send_photo)
    bot.send_document = AsyncMock(side_effect=_fake_send_document)

    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients=set(range(101, 111)),
        content={
            "type": "document",
            "filename": f"tgach_b_{parent_pnum}.jpg",
            "mime_type": "image/jpeg",
            "caption": "🎨 HD-коллаж",
            "is_collage": True,
            "skip_post_header": True,
            "collage_parent_post": parent_pnum,
            "is_nsfw": True,
            "image_bytes": _make_tiny_image_bytes((120, 140, 180)),
            "preview_bytes": _make_tiny_image_bytes((90, 100, 110)),
        },
        reply_info={},
    )
    bc = broadcaster.MessageBroadcaster(cfg)
    bc._persist_uploaded_preview_file_id = AsyncMock(
        side_effect=lambda pfid, **_kw: cfg.content.__setitem__("preview_file_id", pfid) or bc.content.__setitem__("preview_file_id", pfid)
    )
    bc._record_healed_file_id = AsyncMock()

    async def _run_prev(uid: int):
        return await bc._send_collage_preview_singleflight(
            current_content=dict(cfg.content),
            doc_fid_hint=None,
            prev_fid=None,
            prev_bytes=cfg.content["preview_bytes"],
            prev_kwargs={"chat_id": uid, "has_spoiler": True},
        )

    async def _run_doc(uid: int):
        return await bc._send_raw_media_singleflight(
            ct="document",
            file_source=broadcaster.BufferedInputFile(cfg.content["image_bytes"], filename="col.jpg"),
            send_kwargs={"chat_id": uid, "caption": "ok"},
            current_content=dict(cfg.content),
            promoted_to_doc=False,
        )

    await asyncio.gather(
        *[_run_prev(u) for u in range(101, 106)],
        *[_run_doc(u) for u in range(106, 111)],
    )
    assert prev_uploads == 1
    assert doc_uploads == 1
    assert bc.content["file_id"] == "BQAC_doc_once"
    assert bc.content["preview_file_id"] == "AgAC_prev_once"


@pytest.mark.asyncio
async def test_prepare_preview_force_rebuild_reuses_healed_fid_and_keeps_fallback():
    bot = MagicMock(id=999)
    cfg = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={101},
        content={
            "type": "document",
            "is_collage": True,
            "is_nsfw": True,
            "preview_file_id": "AgAC_broken_prev",
            "preview_bytes": _make_tiny_image_bytes((40, 50, 60)),
        },
        reply_info={},
    )
    bc = broadcaster.MessageBroadcaster(cfg)
    bc._failed_media_ids.add("AgAC_broken_prev")
    bc._healed_media_cache["AgAC_broken_prev"] = "AgAC_fresh_prev"
    fid, bts = await bc._prepare_nsfw_collage_preview(dict(cfg.content), None, force_rebuild=True)
    assert fid == "AgAC_fresh_prev"
    assert bts is None

    # If no healed fid and force_rebuild cannot rebuild from empty doc_fid, keep pre_prev fallback
    cfg2 = shared_state.BroadcastConfig(
        bot_instance=bot,
        board_id="b",
        recipients={101},
        content={
            "type": "document",
            "is_collage": True,
            "is_nsfw": True,
            "preview_file_id": "AgAC_broken_prev",
            "preview_bytes": b"\xff\xd8\xff\xe0FALLBACK_PREV",
        },
        reply_info={},
    )
    bc2 = broadcaster.MessageBroadcaster(cfg2)
    bc2._failed_media_ids.add("AgAC_broken_prev")
    fid2, bts2 = await bc2._prepare_nsfw_collage_preview(dict(cfg2.content), None, force_rebuild=True)
    assert fid2 is None
    assert bts2 == b"\xff\xd8\xff\xe0FALLBACK_PREV"


@pytest.mark.asyncio
async def test_delivery_scheduler_wakes_early_when_priority_item_arrives():
    import time
    import delivery_manager

    q: asyncio.Queue = asyncio.Queue()
    cooling_passive = {
        "delivery_phase": "passive",
        "passive_retry_after": time.monotonic() + 20.0,
        "post_num": 100,
    }
    q.put_nowait(cooling_passive)

    async def _inject_priority():
        await asyncio.sleep(0.15)
        q.put_nowait({"post_num": 101, "recipients": {1}})

    inj = asyncio.create_task(_inject_priority())
    t0 = time.monotonic()
    picked, _ = await delivery_manager._get_next_scheduled_item("b", q)
    dt = time.monotonic() - t0
    await inj

    assert picked["post_num"] == 101
    assert dt < 1.5
    q.task_done()
    assert q.qsize() == 1
    rest_item = q.get_nowait()
    assert rest_item["post_num"] == 100
    q.task_done()
    assert q._unfinished_tasks == 0


