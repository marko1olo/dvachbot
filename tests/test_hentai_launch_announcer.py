# -*- coding: utf-8 -*-
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import BufferedInputFile

import common.database as db_mod
import delivery_manager
import hentai_announce_helper as helper
import japanese_translator as jt
import post_processor
import shared_state
from common.bot_helpers import get_telegram_utf16_len
from common.idempotency import idempotency_tracker


@pytest.fixture(autouse=True)
def _clean_launch_test_state():
    idempotency_tracker._records.clear()
    saved_queues = dict(shared_state.message_queues)
    saved_storage = dict(shared_state.messages_storage)
    b_entry = shared_state.board_data["b"]
    sex_entry = shared_state.board_data["sex"]
    had_b_users = "users" in b_entry
    had_sex_users = "users" in sex_entry
    saved_b_users = {k: set(v) for k, v in b_entry["users"].items()} if had_b_users else None
    saved_sex_users = {k: set(v) for k, v in sex_entry["users"].items()} if had_sex_users else None

    shared_state.message_queues["b"] = asyncio.Queue()
    shared_state.message_queues["sex"] = asyncio.Queue()
    b_entry["users"] = {"active": {1001, 1002}, "banned": set()}
    sex_entry["users"] = {"active": {2001, 2002}, "banned": set()}
    b_entry.setdefault("user_state", {})
    sex_entry.setdefault("user_state", {})

    yield

    idempotency_tracker._records.clear()
    shared_state.message_queues.clear()
    shared_state.message_queues.update(saved_queues)
    shared_state.messages_storage.clear()
    shared_state.messages_storage.update(saved_storage)
    if saved_b_users is not None:
        b_entry["users"] = saved_b_users
    else:
        b_entry.pop("users", None)
    if saved_sex_users is not None:
        sex_entry["users"] = saved_sex_users
    else:
        sex_entry.pop("users", None)


def _make_fake_downloads(count: int = 10) -> list[tuple[bytes, str, str]]:
    items: list[tuple[bytes, str, str]] = []
    for i in range(count):
        if i == count - 1 and count >= 2:
            items.append((b"GIF89a_vid_" + bytes([i]), "animation", "mp4"))
        else:
            items.append((b"\xff\xd8\xff\xe0img_" + bytes([i]), "photo", "jpg"))
    return items


@pytest.mark.asyncio
async def test_launch_announcement_sends_both_posts_to_b_and_sex_and_is_idempotent(isolated_test_db):
    bots = {
        "b": MagicMock(id=111111),
        "sex": MagicMock(id=222222),
    }

    captured_fetcher_batches: list[list] = []

    async def fake_collect_downloads(fetcher_tasks, board_id, user_id, source):
        captured_fetcher_batches.append(list(fetcher_tasks))
        return _make_fake_downloads(10)

    captured_params: list[shared_state.NewPostParams] = []

    async def fake_process_new_post(params: shared_state.NewPostParams):
        captured_params.append(params)
        return await post_processor.process_new_post(params)

    with patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("spicy_test.jpg", None, b"\xff\xd8\xff\xe0BANNER"))), \
         patch("post_processor.spawn_task", side_effect=lambda coro, **kw: coro.close() if hasattr(coro, "close") else None), \
         patch("asyncio.sleep", new=AsyncMock()) as mock_sleep:
        res1 = await helper.run_one_shot_b_sex_launch_announcement(
            bots=bots,
            process_new_post_fn=fake_process_new_post,
            collect_downloads_fn=fake_collect_downloads,
            startup_delay_sec=20.0,
        )

    assert res1["b"]["status"] == "sent"
    assert res1["sex"]["status"] == "sent"
    # /b/ gets restrained text/banner notice ONLY (no unsolicited 10-photo NSFW dump);
    # /sex/ gets both guide + live 10-photo showcase pack!
    assert res1["b"]["showcase_count"] == 0
    assert res1["b"]["showcase_post_num"] is None
    assert res1["sex"]["showcase_count"] == 10
    mock_sleep.assert_any_await(20.0)
    mock_sleep.assert_any_await(helper.INTER_BOARD_DELAY_SEC)

    # Verify all 10 diverse 18+ fetchers were invoked ONLY for /sex/
    expected_fetchers = [
        jt.get_nsfw_anime_image,
        jt.get_neko_nsfw_image,
        jt.get_yuri_image,
        jt.get_oppai_image,
        jt.get_ahegao_image,
        jt.get_maid_bikini_image,
        jt.get_milf_image,
        jt.get_succubus_image,
        jt.get_ass_thigh_image,
        jt.get_femboy_image,
    ]
    assert captured_fetcher_batches == [expected_fetchers]

    # /b/ receives 1 restrained guide post; /sex/ receives Post 1 (Guide) + Post 2 (10-pic NSFW album)
    for board_id, expected_recipients in (("b", {1001, 1002}), ("sex", {2001, 2002})):
        q = shared_state.message_queues[board_id]
        queued_items = []
        while not q.empty():
            queued_items.append(q.get_nowait())
        expected_q_len = 2 if board_id == "sex" else 1
        assert len(queued_items) == expected_q_len

        post1 = queued_items[0]
        assert post1["recipients"] == expected_recipients
        c1 = post1["content"]
        assert c1["type"] == "photo"
        assert c1["banner_filename"] == "spicy_test.jpg"
        assert c1["is_system_message"] is True
        assert c1["no_roast"] is True
        assert len(c1["caption"]) <= 980
        full_caption_preview = f"<i>{c1['header']}</i>\n\n{c1['caption']}"
        assert get_telegram_utf16_len(full_caption_preview) <= 1024

        for token in (
            "/fap", "/hentai", "/neko", "/yuri", "/oppai", "/сиськи",
            "/ahegao", "/ахегао", "/ass", "/жопа", "/maid", "/бикини",
            "/milf", "/femboy", "/трап", "/succubus", "/loli", "/waifu",
            "/gatari", "/furry", "/nsfw on", "/menu", "tgach.top/h/", "20",
        ):
            assert token in c1["caption"], f"Missing {token!r} in /{board_id}/ guide"
        assert "МЕГА-ОБНОВЛЕНИЕ" not in c1["caption"]

        kb = post1["keyboard"]
        assert kb is not None
        rows = [[btn.callback_data for btn in row] for row in kb.inline_keyboard]
        assert rows == [
            ["menu_hent5", "menu_hent10"],
            ["menu_18hub"],
            ["menu_neko5", "menu_loli5", "help:hentai"],
        ]

        if board_id == "sex":
            post2 = queued_items[1]
            assert post2["recipients"] == expected_recipients
            c2 = post2["content"]
            assert c2["type"] == "media_group"
            assert len(c2["media"]) == 10
            assert "Живой 18+ микс-пак" not in c2["caption"]
            assert c2["is_nsfw"] is True
            assert c2["is_system_message"] is True
            assert c2["no_roast"] is True
            assert all(isinstance(item["media"], BufferedInputFile) for item in c2["media"])
            assert [item["type"] for item in c2["media"]] == ["photo"] * 9 + ["video"]

    assert len(captured_params) == 1
    assert captured_params[0].board_id == "sex"

    # Verify DB persistence in SystemSettings and Posts (1 on /b/ + 2 on /sex/ = 3 total)
    assert await db_mod.get_system_setting(helper.LAUNCH_SETTING_KEYS["b"]) == "1"
    assert await db_mod.get_system_setting(helper.LAUNCH_SETTING_KEYS["sex"]) == "1"
    assert await db_mod.get_system_setting(helper.LAUNCH_MASTER_SETTING_KEY) == "1"
    async with isolated_test_db.execute("SELECT COUNT(*) FROM Posts") as cur:
        total_posts = (await cur.fetchone())[0]
    assert total_posts == 3

    # Second invocation MUST be a no-op (idempotent)
    captured_fetcher_batches.clear()
    captured_params.clear()
    res2 = await helper.run_one_shot_b_sex_launch_announcement(
        bots=bots,
        process_new_post_fn=fake_process_new_post,
        collect_downloads_fn=fake_collect_downloads,
        startup_delay_sec=0.0,
    )
    assert res2 == {
        "b": {"status": "skipped", "reason": "already_done"},
        "sex": {"status": "skipped", "reason": "already_done"},
    }
    assert captured_fetcher_batches == []
    assert captured_params == []
    assert shared_state.message_queues["b"].empty()
    assert shared_state.message_queues["sex"].empty()


@pytest.mark.asyncio
async def test_launch_partial_failure_retries_only_failed_board(isolated_test_db):
    bots = {"b": MagicMock(id=111111), "sex": MagicMock(id=222222)}
    collect_mock = AsyncMock(return_value=_make_fake_downloads(3))

    call_boards: list[str] = []

    async def flaky_process_new_post(params: shared_state.NewPostParams):
        call_boards.append(params.board_id)
        if params.board_id == "sex":
            raise RuntimeError("transient sex board failure")
        return 7001

    with patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("b.jpg", "fid_b", None))), \
         patch("asyncio.sleep", new=AsyncMock()):
        res_first = await helper.run_one_shot_b_sex_launch_announcement(
            bots=bots,
            process_new_post_fn=flaky_process_new_post,
            collect_downloads_fn=collect_mock,
            startup_delay_sec=0.0,
        )

    assert res_first["b"]["status"] == "sent"
    assert res_first["sex"]["status"] == "failed"
    assert "transient sex board failure" in res_first["sex"]["error"]
    assert await db_mod.get_system_setting(helper.LAUNCH_SETTING_KEYS["b"]) == "1"
    assert await db_mod.get_system_setting(helper.LAUNCH_SETTING_KEYS["sex"]) == ""
    assert await db_mod.get_system_setting(helper.LAUNCH_MASTER_SETTING_KEY) == ""

    # Clear queues and retry with fixed process_new_post_fn
    while not shared_state.message_queues["b"].empty():
        shared_state.message_queues["b"].get_nowait()
    while not shared_state.message_queues["sex"].empty():
        shared_state.message_queues["sex"].get_nowait()
    call_boards.clear()

    async def healthy_process_new_post(params: shared_state.NewPostParams):
        call_boards.append(params.board_id)
        return await post_processor.process_new_post(params)

    with patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("sex.jpg", "fid_s", None))), \
         patch("post_processor.spawn_task", side_effect=lambda coro, **kw: coro.close() if hasattr(coro, "close") else None), \
         patch("asyncio.sleep", new=AsyncMock()):
        res_retry = await helper.run_one_shot_b_sex_launch_announcement(
            bots=bots,
            process_new_post_fn=healthy_process_new_post,
            collect_downloads_fn=collect_mock,
            startup_delay_sec=0.0,
        )

    assert res_retry["b"] == {"status": "skipped", "reason": "already_done"}
    assert res_retry["sex"]["status"] == "sent"
    assert res_retry["sex"]["announce_post_num"] is None  # Post 1 was already sent before crash
    assert res_retry["sex"]["showcase_count"] == 3
    assert call_boards == ["sex"]
    assert shared_state.message_queues["b"].empty()
    assert shared_state.message_queues["sex"].qsize() == 1
    retry_item = shared_state.message_queues["sex"].get_nowait()
    assert retry_item["content"]["type"] == "media_group"
    assert await db_mod.get_system_setting(helper.LAUNCH_SETTING_KEYS["sex"]) == "1"
    assert await db_mod.get_system_setting(helper.LAUNCH_MASTER_SETTING_KEY) == "1"


@pytest.mark.asyncio
async def test_launch_partial_failure_before_post1_sends_both_posts_on_retry(isolated_test_db):
    bots = {"b": MagicMock(id=111111), "sex": MagicMock(id=222222)}
    collect_mock = AsyncMock(return_value=_make_fake_downloads(2))
    orig_enqueue = shared_state.enqueue_board_message

    async def fail_sex_enqueue(board_id: str, item: dict) -> bool:
        if board_id == "sex":
            return False
        return await orig_enqueue(board_id, item)

    async def fake_process_new_post(params: shared_state.NewPostParams):
        return await post_processor.process_new_post(params)

    with patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("b.jpg", "fid_b", None))), \
         patch("post_processor.spawn_task", side_effect=lambda coro, **kw: coro.close() if hasattr(coro, "close") else None), \
         patch("shared_state.enqueue_board_message", side_effect=fail_sex_enqueue), \
         patch("asyncio.sleep", new=AsyncMock()):
        res1 = await helper.run_one_shot_b_sex_launch_announcement(
            bots=bots,
            process_new_post_fn=fake_process_new_post,
            collect_downloads_fn=collect_mock,
            startup_delay_sec=0.0,
        )

    assert res1["b"]["status"] == "sent"
    assert res1["sex"]["status"] == "failed"
    assert await db_mod.get_system_setting(f"{helper.LAUNCH_SETTING_KEYS['sex']}_post1") == ""

    while not shared_state.message_queues["b"].empty():
        shared_state.message_queues["b"].get_nowait()

    with patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("sex.jpg", "fid_s", None))), \
         patch("post_processor.spawn_task", side_effect=lambda coro, **kw: coro.close() if hasattr(coro, "close") else None), \
         patch("asyncio.sleep", new=AsyncMock()):
        res2 = await helper.run_one_shot_b_sex_launch_announcement(
            bots=bots,
            process_new_post_fn=fake_process_new_post,
            collect_downloads_fn=collect_mock,
            startup_delay_sec=0.0,
        )

    assert res2["b"] == {"status": "skipped", "reason": "already_done"}
    assert res2["sex"]["status"] == "sent"
    assert res2["sex"]["announce_post_num"] is not None
    assert shared_state.message_queues["b"].empty()
    assert shared_state.message_queues["sex"].qsize() == 2


@pytest.mark.asyncio
async def test_launch_showcase_fallbacks_single_and_zero_downloads(isolated_test_db):
    bots = {"b": MagicMock(id=111111), "sex": MagicMock(id=222222)}
    captured_posts: list[shared_state.NewPostParams] = []

    async def fake_collect(fetcher_tasks, board_id, user_id, source):
        if board_id == "sex":
            return [(b"\xff\xd8\xff\xe0single", "photo", "jpg")]
        return []

    async def fake_process_new_post(params: shared_state.NewPostParams):
        captured_posts.append(params)
        return 8001

    with patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("", None, None))), \
         patch("asyncio.sleep", new=AsyncMock()):
        res = await helper.run_one_shot_b_sex_launch_announcement(
            bots=bots,
            process_new_post_fn=fake_process_new_post,
            collect_downloads_fn=fake_collect,
            startup_delay_sec=0.0,
        )

    assert res["b"]["status"] == "sent"
    assert res["b"]["showcase_count"] == 0
    assert res["b"]["showcase_post_num"] is None
    assert res["sex"]["status"] == "sent"
    assert res["sex"]["showcase_count"] == 1

    # Banner unavailable -> Post 1 falls back cleanly to text-only with keyboard intact
    b_post1 = shared_state.message_queues["b"].get_nowait()
    sex_post1 = shared_state.message_queues["sex"].get_nowait()
    assert b_post1["content"]["type"] == "text"
    assert sex_post1["content"]["type"] == "text"
    assert b_post1["keyboard"] is not None
    assert sex_post1["keyboard"] is not None

    # Only /sex/ triggers showcase post; 1 downloaded item -> single media post (not media_group)
    assert len(captured_posts) == 1
    assert captured_posts[0].board_id == "sex"
    assert captured_posts[0].content["type"] == "photo"
    assert captured_posts[0].content["image_bytes"] == b"\xff\xd8\xff\xe0single"
    assert captured_posts[0].content["is_nsfw"] is True
    assert captured_posts[0].content["is_system_message"] is True
    assert captured_posts[0].content["no_roast"] is True

    # Verify zero-download showcase skips cleanly without crashing
    async with isolated_test_db.execute("DELETE FROM SystemSettings") as _:
        pass
    await isolated_test_db.commit()
    captured_posts.clear()
    with patch("banner_manager.get_banner_delivery_payload_async", new=AsyncMock(return_value=("", None, None))), \
         patch("asyncio.sleep", new=AsyncMock()):
        res_zero = await helper.run_one_shot_b_sex_launch_announcement(
            bots=bots,
            process_new_post_fn=fake_process_new_post,
            collect_downloads_fn=AsyncMock(return_value=[]),
            startup_delay_sec=0.0,
        )
    assert res_zero["sex"]["status"] == "sent"
    assert res_zero["sex"]["showcase_count"] == 0
    assert captured_posts == []


@pytest.mark.asyncio
async def test_launch_durability_and_json_serializer_compatibility(isolated_test_db):
    post1_content = {
        "type": "photo",
        "file_id": None,
        "image_bytes": b"\xff\xd8\xff\xe0banner_bytes",
        "banner_filename": "spicy.jpg",
        "caption": helper.build_launch_announcement_text("b"),
        "text": helper.build_launch_announcement_text("b"),
        "is_system_message": True,
        "no_roast": True,
        "archive_allowed": True,
    }
    pnum1 = await db_mod.create_post(
        author_id=0,
        board_id="b",
        content=post1_content,
        timestamp=1700000000.0,
        is_from_site=False,
        stream="ru",
    )
    assert isinstance(pnum1, int) and pnum1 > 0
    await db_mod.update_post_content(pnum1, post1_content)

    item1 = {
        "recipients": {1001},
        "content": post1_content,
        "post_num": pnum1,
        "board_id": "b",
        "keyboard": helper.build_launch_announcement_keyboard(),
    }
    assert delivery_manager._queue_item_can_be_durable(item1) is False
    assert await shared_state.enqueue_board_message("b", item1) is True

    post2_content = helper.build_showcase_content(_make_fake_downloads(4), "sex")
    assert post2_content is not None
    pnum2 = await db_mod.create_post(
        author_id=0,
        board_id="sex",
        content=post2_content,
        timestamp=1700000001.0,
        is_from_site=False,
        stream="ru",
    )
    assert isinstance(pnum2, int) and pnum2 > 0
    await db_mod.update_post_content(pnum2, post2_content)

    item2 = {
        "recipients": {2001},
        "content": post2_content,
        "post_num": pnum2,
        "board_id": "sex",
        "keyboard": None,
    }
    assert delivery_manager._queue_item_can_be_durable(item2) is False
    assert await shared_state.enqueue_board_message("sex", item2) is True

    async with isolated_test_db.execute("SELECT content FROM Posts WHERE post_num = ?", (pnum2,)) as cur:
        saved_json = (await cur.fetchone())[0]
    parsed = json.loads(saved_json)
    assert parsed["type"] == "media_group"
    assert parsed["is_nsfw"] is True
    assert parsed["is_system_message"] is True
    assert parsed["no_roast"] is True
    assert len(parsed["media"]) == 4
