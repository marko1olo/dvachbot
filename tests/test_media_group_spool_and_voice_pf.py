import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import BufferedInputFile

import broadcaster
import delivery_manager
import shared_state
from broadcaster import MessageBroadcaster, _format_main_text
from common.database import create_post
from common.db_pool import get_pool


@pytest.mark.asyncio
async def test_create_post_persists_voice_and_audio_postfiles_and_skips_stubs(isolated_test_db):
    now = time.time()
    voice_fid = "AwACAgIAAxk_test_voice_fid_633237"
    audio_fid = "CQACAgIAAxk_test_audio_fid_633238"
    stub_fid = "<объект файла: file.jpg>"

    p_voice = await create_post(
        author_id=1890028643,
        board_id="b",
        content={"type": "voice", "file_id": voice_fid, "caption": ""},
        timestamp=now,
    )
    p_audio = await create_post(
        author_id=1890028643,
        board_id="b",
        content={"type": "audio", "file_id": audio_fid, "caption": "track"},
        timestamp=now + 1,
    )
    p_stub = await create_post(
        author_id=7414244332,
        board_id="sex",
        content={"type": "media_group", "media": [{"type": "photo", "media": stub_fid}]},
        timestamp=now + 2,
    )
    assert p_voice and p_audio and p_stub

    db = await get_pool()
    async with db.execute(
        "SELECT file_type, original_file_id FROM PostFiles WHERE post_num = ?", (p_voice,)
    ) as cur:
        assert await cur.fetchall() == [("voice", voice_fid)]

    async with db.execute(
        "SELECT file_type, original_file_id FROM PostFiles WHERE post_num = ?", (p_audio,)
    ) as cur:
        assert await cur.fetchall() == [("audio", audio_fid)]

    async with db.execute(
        "SELECT file_id, file_type FROM FileRegistry WHERE file_id IN (?, ?)",
        (voice_fid, audio_fid),
    ) as cur:
        fr_rows = set(await cur.fetchall())
        assert fr_rows == {(voice_fid, "voice"), (audio_fid, "audio")}

    async with db.execute(
        "SELECT COUNT(*) FROM PostFiles WHERE post_num = ?", (p_stub,)
    ) as cur:
        assert (await cur.fetchone())[0] == 0


def test_spool_and_cleanup_media_group_buffered_input_files(tmp_path, monkeypatch):
    spool_dir = tmp_path / "delivery_media"
    monkeypatch.setattr(delivery_manager, "_DELIVERY_MEDIA_DIR", str(spool_dir))
    monkeypatch.setattr(shared_state, "DURABLE_DELIVERY_QUEUE_ENABLED", True)

    post_num = 633275
    content = {
        "type": "media_group",
        "caption": "album",
        "media": [
            {"type": "photo", "media": BufferedInputFile(b"\xff\xd8\xff\xe0img0", filename="file.jpg")},
            {"type": "photo", "media": BufferedInputFile(b"\x89PNGimg1", filename="file.png")},
            {"type": "video", "media": BufferedInputFile(b"\x00\x00\x00\x18ftypvid2", filename="clip.mp4")},
        ],
    }

    assert delivery_manager._contains_volatile_payload(content) is True
    spooled = delivery_manager._spool_volatile_media_for_durable(post_num, content)
    assert spooled is not content
    assert delivery_manager._contains_volatile_payload(spooled) is False

    item = {
        "post_num": post_num,
        "recipients": {101, 102},
        "content": spooled,
        "delivery_phase": "full",
    }
    assert delivery_manager._queue_item_can_be_durable(item) is True

    expected_files = []
    for idx, ext in ((0, "jpg"), (1, "png"), (2, "mp4")):
        it = spooled["media"][idx]
        assert "media" not in it
        assert "file_path" in it
        fp = it["file_path"]
        assert os.path.basename(fp) == f"mg_{post_num}_{idx}.{ext}"
        assert os.path.isfile(fp)
        expected_files.append(fp)

    delivery_manager._cleanup_delivery_media(post_num)
    for fp in expected_files:
        assert not os.path.exists(fp)


def test_broadcaster_voice_caption_preserves_parent_ref_and_dedups_caller_ref():
    # target_mode="both": reply_to_post=caller (222), caption=">>parent" (111) -> keep >>111
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": ">>111",
            }
        )
        == "<code>&gt;&gt;111</code>"
    )
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": "&gt;&gt;111",
            }
        )
        == "<code>&gt;&gt;111</code>"
    )
    # Same ref as reply_to_post -> deduplicated (empty)
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": ">>222",
            }
        )
        is None
    )
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": "🔥 Разъёб от Киберчеда (>>111)",
            }
        )
        == "<code>&gt;&gt;111</code>"
    )
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": "🔥 Разъёб от Киберчеда (>>222)",
            }
        )
        is None
    )
    # Parenthesized refs and trailing thread links
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": "(>>111)",
            }
        )
        == "<code>&gt;&gt;111</code>"
    )
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": "(>>222)",
            }
        )
        is None
    )
    thread_link = '🧵 <a href="https://tgach.top/b/res/1.html#2">[Тред: t]</a>'
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": f">>111\n\n{thread_link}",
            }
        )
        == f"<code>&gt;&gt;111</code>\n\n{thread_link}"
    )
    assert (
        _format_main_text(
            {
                "type": "voice",
                "is_cyberchad": True,
                "reply_to_post": 222,
                "caption": f">>222\n\n{thread_link}",
            }
        )
        == thread_link
    )


@pytest.mark.asyncio
async def test_persist_uploaded_media_group_replaces_stubs_and_writes_postfiles(
    isolated_test_db, tmp_path
):
    now = time.time()
    fp0 = tmp_path / "mg_0.jpg"
    fp1 = tmp_path / "mg_1.png"
    fp0.write_bytes(b"img0")
    fp1.write_bytes(b"img1")

    post_num = await create_post(
        author_id=7414244332,
        board_id="sex",
        content={
            "type": "media_group",
            "caption": "test",
            "media": [
                {"type": "photo", "media": "<объект файла: file.jpg>", "file_path": str(fp0)},
                {"type": "photo", "media": "<объект файла: file.png>", "file_path": str(fp1)},
            ],
        },
        timestamp=now,
    )
    assert post_num

    bc = MessageBroadcaster(
        shared_state.BroadcastConfig(
            bot_instance=MagicMock(id=1),
            board_id="sex",
            recipients={1},
            content={
                "type": "media_group",
                "post_num": post_num,
                "media": [
                    {"type": "photo", "file_path": str(fp0)},
                    {"type": "photo", "file_path": str(fp1)},
                ],
            },
        )
    )
    await bc._persist_uploaded_media_group_file_ids(
        [(0, "photo", "AgAC_real_0"), (1, "photo", "AgAC_real_1")]
    )
    # Second call must be idempotent (no duplicate PostFiles)
    await bc._persist_uploaded_media_group_file_ids(
        [(0, "photo", "AgAC_real_0"), (1, "photo", "AgAC_real_1")]
    )

    db = await get_pool()
    async with db.execute("SELECT content FROM Posts WHERE post_num = ?", (post_num,)) as cur:
        saved = json.loads((await cur.fetchone())[0])
    assert saved["media"][0]["file_id"] == "AgAC_real_0"
    assert saved["media"][1]["file_id"] == "AgAC_real_1"
    assert "file_path" not in saved["media"][0]
    assert "<объект файла" not in json.dumps(saved, ensure_ascii=False)

    async with db.execute(
        "SELECT file_type, original_file_id FROM PostFiles WHERE post_num = ? ORDER BY id ASC",
        (post_num,),
    ) as cur:
        assert await cur.fetchall() == [("photo", "AgAC_real_0"), ("photo", "AgAC_real_1")]

    # Non-stub valid file_id must NOT be overwritten on subsequent call
    bc2 = MessageBroadcaster(
        shared_state.BroadcastConfig(
            bot_instance=MagicMock(id=2),
            board_id="sex",
            recipients={1},
            content={"type": "media_group", "post_num": post_num, "media": saved["media"]},
        )
    )
    await bc2._persist_uploaded_media_group_file_ids([(0, "photo", "AgAC_other_bot_0")])
    async with db.execute("SELECT content FROM Posts WHERE post_num = ?", (post_num,)) as cur:
        saved2 = json.loads((await cur.fetchone())[0])
    assert saved2["media"][0]["file_id"] == "AgAC_real_0"


@pytest.mark.asyncio
async def test_broadcaster_media_group_restores_spooled_file_path_and_persists(
    isolated_test_db, tmp_path
):
    fp0 = tmp_path / "mg_1_0.jpg"
    fp1 = tmp_path / "mg_1_1.png"
    fp0.write_bytes(b"spooled-0")
    fp1.write_bytes(b"spooled-1")

    post_num = await create_post(
        author_id=7414244332,
        board_id="sex",
        content={
            "type": "media_group",
            "media": [
                {"type": "photo", "file_path": str(fp0)},
                {"type": "photo", "file_path": str(fp1)},
            ],
        },
        timestamp=time.time(),
    )
    assert post_num

    shared_state.board_data.setdefault(
        "sex", {"users": {"active": {101}, "banned": set()}, "user_settings": {}}
    )
    shared_state.board_data["sex"]["users"]["active"].add(101)

    mock_bot = AsyncMock()
    mock_bot.id = 1
    mock_bot.send_media_group = AsyncMock(
        return_value=[
            SimpleNamespace(message_id=10, photo=[SimpleNamespace(file_id="AgAC_spooled_0")], video=None, document=None, audio=None),
            SimpleNamespace(message_id=11, photo=[SimpleNamespace(file_id="AgAC_spooled_1")], video=None, document=None, audio=None),
        ]
    )

    bc = MessageBroadcaster(
        shared_state.BroadcastConfig(
            bot_instance=mock_bot,
            board_id="sex",
            recipients={101},
            content={
                "type": "media_group",
                "post_num": post_num,
                "header": f"Пост №{post_num}",
                "media": [
                    {"type": "photo", "file_path": str(fp0)},
                    {"type": "photo", "file_path": str(fp1)},
                ],
            },
        )
    )
    await bc.broadcast()
    mock_bot.send_media_group.assert_awaited_once()
    sent_media = mock_bot.send_media_group.call_args.kwargs["media"]
    assert len(sent_media) == 2
    assert isinstance(sent_media[0].media, BufferedInputFile)
    assert sent_media[0].media.data == b"spooled-0"
    assert isinstance(sent_media[1].media, BufferedInputFile)
    assert sent_media[1].media.data == b"spooled-1"

    db = await get_pool()
    async with db.execute(
        "SELECT original_file_id FROM PostFiles WHERE post_num = ? ORDER BY id ASC",
        (post_num,),
    ) as cur:
        assert await cur.fetchall() == [("AgAC_spooled_0",), ("AgAC_spooled_1",)]



@pytest.mark.asyncio
async def test_broadcaster_media_group_prune_preserves_original_db_slots(
    isolated_test_db, tmp_path
):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMediaGroup

    fps = []
    for i in range(3):
        p = tmp_path / f"mg_p_{i}.jpg"
        p.write_bytes(f"img-{i}".encode("ascii"))
        fps.append(p)

    post_num = await create_post(
        author_id=7414244332,
        board_id="sex",
        content={
            "type": "media_group",
            "media": [
                {"type": "photo", "media": "<объект файла: bad0.jpg>", "file_path": str(fps[0])},
                {"type": "photo", "media": "<объект файла: ok1.jpg>", "file_path": str(fps[1])},
                {"type": "photo", "media": "<объект файла: ok2.jpg>", "file_path": str(fps[2])},
            ],
        },
        timestamp=time.time(),
    )
    assert post_num

    shared_state.board_data.setdefault(
        "sex", {"users": {"active": {101}, "banned": set()}, "user_settings": {}}
    )
    shared_state.board_data["sex"]["users"]["active"].add(101)

    mock_bot = AsyncMock()
    mock_bot.id = 1
    calls = {"n": 0}

    async def fake_send_mg(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TelegramBadRequest(
                method=SendMediaGroup(chat_id=101, media=[]),
                message="Bad Request: failed to send message #1 with the error message \"PHOTO_INVALID_DIMENSIONS\"",
            )
        return [
            SimpleNamespace(message_id=21, photo=[SimpleNamespace(file_id="AgAC_slot1")], video=None, document=None, audio=None),
            SimpleNamespace(message_id=22, photo=[SimpleNamespace(file_id="AgAC_slot2")], video=None, document=None, audio=None),
        ]

    mock_bot.send_media_group = AsyncMock(side_effect=fake_send_mg)

    bc = MessageBroadcaster(
        shared_state.BroadcastConfig(
            bot_instance=mock_bot,
            board_id="sex",
            recipients={101},
            content={
                "type": "media_group",
                "post_num": post_num,
                "header": f"Пост №{post_num}",
                "media": [
                    {"type": "photo", "file_path": str(fps[0])},
                    {"type": "photo", "file_path": str(fps[1])},
                    {"type": "photo", "file_path": str(fps[2])},
                ],
            },
        )
    )
    await bc.broadcast()
    assert calls["n"] == 2

    db = await get_pool()
    async with db.execute("SELECT content FROM Posts WHERE post_num = ?", (post_num,)) as cur:
        saved = json.loads((await cur.fetchone())[0])
    # Slot 0 was pruned -> MUST NOT receive slot 1's file_id
    assert "file_id" not in saved["media"][0]
    assert saved["media"][1]["file_id"] == "AgAC_slot1"
    assert saved["media"][2]["file_id"] == "AgAC_slot2"

    async with db.execute(
        "SELECT original_file_id FROM PostFiles WHERE post_num = ? ORDER BY id ASC",
        (post_num,),
    ) as cur:
        assert await cur.fetchall() == [("AgAC_slot1",), ("AgAC_slot2",)]


@pytest.mark.asyncio
async def test_broadcaster_media_group_single_surviving_message_persists(
    isolated_test_db, tmp_path
):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMediaGroup

    fp0 = tmp_path / "mg_s_0.jpg"
    fp1 = tmp_path / "mg_s_1.jpg"
    fp0.write_bytes(b"bad-0")
    fp1.write_bytes(b"good-1")

    post_num = await create_post(
        author_id=7414244332,
        board_id="sex",
        content={
            "type": "media_group",
            "media": [
                {"type": "photo", "media": "<объект файла: s0.jpg>", "file_path": str(fp0)},
                {"type": "photo", "media": "<объект файла: s1.jpg>", "file_path": str(fp1)},
            ],
        },
        timestamp=time.time(),
    )
    assert post_num

    shared_state.board_data.setdefault(
        "sex", {"users": {"active": {101}, "banned": set()}, "user_settings": {}}
    )
    shared_state.board_data["sex"]["users"]["active"].add(101)

    mock_bot = AsyncMock()
    mock_bot.id = 1
    mock_bot.send_media_group = AsyncMock(
        side_effect=TelegramBadRequest(
            method=SendMediaGroup(chat_id=101, media=[]),
            message="Bad Request: failed to send message #1",
        )
    )
    mock_bot.send_photo = AsyncMock(
        return_value=SimpleNamespace(
            message_id=31,
            photo=[SimpleNamespace(file_id="AgAC_surviving_1")],
            video=None,
            document=None,
            audio=None,
        )
    )

    bc = MessageBroadcaster(
        shared_state.BroadcastConfig(
            bot_instance=mock_bot,
            board_id="sex",
            recipients={101},
            content={
                "type": "media_group",
                "post_num": post_num,
                "header": f"Пост №{post_num}",
                "media": [
                    {"type": "photo", "file_path": str(fp0)},
                    {"type": "photo", "file_path": str(fp1)},
                ],
            },
        )
    )
    await bc.broadcast()
    mock_bot.send_photo.assert_awaited_once()

    db = await get_pool()
    async with db.execute("SELECT content FROM Posts WHERE post_num = ?", (post_num,)) as cur:
        saved = json.loads((await cur.fetchone())[0])
    assert "file_id" not in saved["media"][0]
    assert saved["media"][1]["file_id"] == "AgAC_surviving_1"

    async with db.execute(
        "SELECT original_file_id FROM PostFiles WHERE post_num = ?", (post_num,)
    ) as cur:
        assert await cur.fetchall() == [("AgAC_surviving_1",)]


@pytest.mark.asyncio
async def test_post_processor_author_timeout_keeps_media_group_for_spool_and_no_dup(
    isolated_test_db, tmp_path, monkeypatch
):
    import post_processor

    spool_dir = tmp_path / "delivery_media"
    monkeypatch.setattr(delivery_manager, "_DELIVERY_MEDIA_DIR", str(spool_dir))
    monkeypatch.setattr(shared_state, "DURABLE_DELIVERY_QUEUE_ENABLED", True)

    ctx = post_processor.NewPostContext(
        bot_instance=AsyncMock(id=1),
        board_id="sex",
        user_id=501,
        content={
            "type": "media_group",
            "caption": "album",
            "media": [
                {"type": "photo", "media": BufferedInputFile(b"raw-a", filename="a.jpg")},
                {"type": "photo", "media": BufferedInputFile(b"raw-b", filename="b.jpg")},
            ],
        },
        reply_to_post=None,
        is_shadow_muted=False,
        stream="ru",
    )
    proc = post_processor.NewPostProcessor(ctx)
    proc.current_post_num = 633999
    proc.recipients = {502, 503}

    await proc._apply_content_transformations()
    assert proc.author_content["media"] is not proc.final_content["media"]
    assert proc.author_content["media"][0] is not proc.final_content["media"][0]

    # Simulate author send mutating author_content['media'] before timing out
    proc.author_content["media"].pop(0)
    proc.author_content["media"][0]["media"] = "<объект файла: b.jpg>"
    proc._author_send_timed_out = True
    proc.author_results = None

    enqueued = []

    async def fake_enqueue(board_id, payload):
        enqueued.append((board_id, payload))

    monkeypatch.setattr(delivery_manager, "enqueue_board_message", fake_enqueue)
    monkeypatch.setattr(post_processor, "_forward_post_to_realtime_archive", AsyncMock())
    monkeypatch.setattr(post_processor, "spawn_task", lambda coro: coro.close())

    await proc._enqueue_and_notify()
    assert len(enqueued) == 1
    _board, payload = enqueued[0]
    assert 501 not in payload["recipients"]
    assert payload["recipients"] == {502, 503}
    assert len(payload["content"]["media"]) == 2
    assert isinstance(payload["content"]["media"][0]["media"], BufferedInputFile)
    spooled = delivery_manager._spool_volatile_media_for_durable(proc.current_post_num, payload["content"])
    assert delivery_manager._contains_volatile_payload(spooled) is False
    assert all(os.path.isfile(it["file_path"]) for it in spooled["media"])
