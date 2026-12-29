import json
import time

import pytest

from common.database import db_transaction
from site_tgach.tagging_worker import (
    get_tasks,
)


@pytest.mark.asyncio
async def test_secondary_file_id_registration_via_tags_registry(isolated_test_db):
    """Test that processing a secondary file_id with an existing SHA creates a composite record."""
    db = isolated_test_db

    sha_primary = "59d285622f422028b9ea047885346c6d752cca2a3b2b84c778e05d229157a9a3"
    fid_primary = "FID_PRIMARY_001"
    fid_secondary = "FID_SECONDARY_002"
    tags_initial = "megumin, explosion, anime"
    desc_initial = "Megumin casting explosion"
    phash = "1010101010101010"
    b_hash = "L6PZfSi_.AyE_3t7t7R**0o#DgR4"
    file_type = "photo"
    thumb_id = "THUMB_SEC_002"

    # 1. Insert primary row into FileRegistry
    async with db_transaction(db):
        await db.execute(
            """
            INSERT INTO FileRegistry 
            (sha256, phash, file_id, thumbnail_id, file_type, created_at, blurhash, tags, description)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (sha_primary, phash, fid_primary, None, file_type, time.time(), b_hash, tags_initial, desc_initial),
        )

    # 2. Simulate _save_tags_registry logic for fid_secondary sharing sha_primary
    updated_tags = "megumin, explosion, anime, updated"
    updated_desc = "Megumin casting explosion updated"

    async with db_transaction(db):
        async with db.execute(
            """
            UPDATE FileRegistry 
            SET tags = ?, description = COALESCE(?, description), phash = ?, blurhash = ?
            WHERE file_id = ?
            """,
            (updated_tags, updated_desc, phash, b_hash, fid_secondary),
        ) as cursor:
            updated_rows = cursor.rowcount

        if updated_rows == 0:
            async with db.execute(
                "SELECT file_id FROM FileRegistry WHERE sha256 = ?",
                (sha_primary,),
            ) as cursor:
                existing_sha_row = await cursor.fetchone()

            if existing_sha_row:
                await db.execute(
                    """
                    UPDATE FileRegistry 
                    SET tags = ?, description = COALESCE(?, description), phash = ?, blurhash = ?
                    WHERE sha256 = ?
                    """,
                    (updated_tags, updated_desc, phash, b_hash, sha_primary),
                )
                sec_sha = f"{sha_primary}_{fid_secondary}"
                await db.execute(
                    """
                    INSERT OR REPLACE INTO FileRegistry 
                    (sha256, phash, file_id, thumbnail_id, file_type, created_at, blurhash, tags, description)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sec_sha,
                        phash,
                        fid_secondary,
                        thumb_id,
                        file_type,
                        time.time(),
                        b_hash,
                        updated_tags,
                        updated_desc,
                    ),
                )

    # 3. Assertions: Both primary and secondary file_ids are now present in FileRegistry
    async with db.execute("SELECT file_id, sha256, tags, description FROM FileRegistry WHERE file_id = ?", (fid_primary,)) as cursor:
        row_prim = await cursor.fetchone()
    assert row_prim is not None
    assert row_prim[0] == fid_primary
    assert row_prim[1] == sha_primary
    assert row_prim[2] == updated_tags

    async with db.execute("SELECT file_id, sha256, tags, description, thumbnail_id FROM FileRegistry WHERE file_id = ?", (fid_secondary,)) as cursor:
        row_sec = await cursor.fetchone()
    assert row_sec is not None
    assert row_sec[0] == fid_secondary
    assert row_sec[1] == f"{sha_primary}_{fid_secondary}"
    assert row_sec[2] == updated_tags
    assert row_sec[4] == thumb_id


@pytest.mark.asyncio
async def test_get_tasks_gap_filtering_for_secondary_file_id(isolated_test_db):
    """Test that get_tasks properly extracts missing fids and excludes already-registered secondary fids."""
    db = isolated_test_db

    sha_banner = "9befce4af38d63fc8f8dced4619f79f910ce23fd3a5d414ed13979bd78f941a6"
    fid_primary = "FID_BANNER_PRIMARY"
    fid_secondary_1 = "FID_BANNER_SEC_1"
    fid_secondary_2 = "FID_BANNER_SEC_2"
    fid_album_item = "FID_ALBUM_ITEM_3"

    # Insert primary in FileRegistry
    async with db_transaction(db):
        await db.execute(
            """
            INSERT INTO FileRegistry (sha256, file_id, file_type, tags, phash, created_at)
            VALUES (?, ?, 'photo', 'banner, newspaper', 'phash_primary', ?)
            """,
            (sha_banner, fid_primary, time.time()),
        )

        # Insert Posts referencing fid_secondary_1 (in files), fid_secondary_2 (single content), fid_album_item (in media)
        await db.execute(
            """
            INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp)
            VALUES (1001, 'b', '1000', 123, ?, ?)
            """,
            (
                json.dumps({
                    "files": [
                        {"original_file_id": fid_secondary_1, "type": "photo", "file_name": "banner1.jpg"}
                    ]
                }),
                time.time(),
            ),
        )
        await db.execute(
            """
            INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp)
            VALUES (1002, 'b', '1000', 123, ?, ?)
            """,
            (
                json.dumps({
                    "file_id": fid_secondary_2,
                    "type": "photo",
                    "file_name": "banner2.jpg"
                }),
                time.time(),
            ),
        )
        await db.execute(
            """
            INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp)
            VALUES (1003, 'b', '1000', 123, ?, ?)
            """,
            (
                json.dumps({
                    "media": [
                        {"media": fid_album_item, "type": "photo"}
                    ]
                }),
                time.time(),
            ),
        )

    # 1. Before recording secondary IDs, get_tasks should return them as gap tasks
    tasks = await get_tasks(db, limit=10)
    task_fids = [t["fid"] for t in tasks]
    assert fid_secondary_1 in task_fids
    assert fid_secondary_2 in task_fids
    assert fid_album_item in task_fids
    assert fid_primary not in task_fids  # primary already in FileRegistry

    # 2. Record secondary IDs in FileRegistry with composite keys
    async with db_transaction(db):
        for fid in (fid_secondary_1, fid_secondary_2, fid_album_item):
            sec_sha = f"{sha_banner}_{fid}"
            await db.execute(
                """
                INSERT OR REPLACE INTO FileRegistry (sha256, file_id, file_type, tags, phash, created_at)
                VALUES (?, ?, 'photo', 'banner, newspaper', ?, ?)
                """,
                (sec_sha, fid, f"phash_{fid}", time.time()),
            )

    # 3. After recording, get_tasks gap query must NOT return any of the secondary IDs
    tasks_after = await get_tasks(db)
    task_fids_after = [t["fid"] for t in tasks_after]
    assert fid_secondary_1 not in task_fids_after
    assert fid_secondary_2 not in task_fids_after
    assert fid_album_item not in task_fids_after
    assert len(tasks_after) == 0


@pytest.mark.asyncio
async def test_no_infinite_redownload_or_skip_spam(isolated_test_db):
    """Test that end-to-end task retrieval and saving prevents infinite re-download loops for duplicate SHA media."""
    db = isolated_test_db

    sha_const = "ce09c38680bc7ccde75f63f43cd1306c3e8649f52d2e75c14a0c963b1e9336d7"
    fid_1 = "FID_POST_508024_A"
    fid_2 = "FID_POST_508024_B"

    # Create post 508024 with fid_1
    async with db_transaction(db):
        await db.execute(
            """
            INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp)
            VALUES (508024, 'b', '508000', 999, ?, ?)
            """,
            (
                json.dumps({
                    "files": [{"original_file_id": fid_1, "type": "photo"}]
                }),
                time.time(),
            ),
        )

    # Fetch initial tasks
    tasks = await get_tasks(db)
    assert len(tasks) == 1
    assert tasks[0]["fid"] == fid_1

    # Simulate worker processing fid_1
    async with db_transaction(db):
        await db.execute(
            """
            INSERT INTO FileRegistry (sha256, phash, file_id, file_type, tags, description, created_at)
            VALUES (?, 'phash1', ?, 'photo', 'gigachad, banner', 'Abu Gigachad', ?)
            """,
            (sha_const, fid_1, time.time()),
        )

    # Create post 508025 with fid_2 (same underlying image)
    async with db_transaction(db):
        await db.execute(
            """
            INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp)
            VALUES (508025, 'b', '508000', 999, ?, ?)
            """,
            (
                json.dumps({
                    "files": [{"original_file_id": fid_2, "type": "photo"}]
                }),
                time.time(),
            ),
        )

    # get_tasks returns fid_2
    tasks = await get_tasks(db)
    assert len(tasks) == 1
    assert tasks[0]["fid"] == fid_2

    # Worker detects existing tags for SHA ce09c386... and executes _save_tags_registry logic
    tags = "gigachad, banner"
    description = "Abu Gigachad"
    phash = "phash1"
    b_hash = "bhash1"

    async with db_transaction(db):
        async with db.execute(
            """
            UPDATE FileRegistry 
            SET tags = ?, description = COALESCE(?, description), phash = ?, blurhash = ?
            WHERE file_id = ?
            """,
            (tags, description, phash, b_hash, fid_2),
        ) as cursor:
            updated_rows = cursor.rowcount

        if updated_rows == 0:
            async with db.execute(
                "SELECT file_id FROM FileRegistry WHERE sha256 = ?",
                (sha_const,),
            ) as cursor:
                existing_sha_row = await cursor.fetchone()

            if existing_sha_row:
                sec_sha = f"{sha_const}_{fid_2}"
                await db.execute(
                    """
                    INSERT OR REPLACE INTO FileRegistry 
                    (sha256, phash, file_id, thumbnail_id, file_type, created_at, blurhash, tags, description)
                    VALUES (?, ?, ?, ?, 'photo', ?, ?, ?, ?)
                    """,
                    (sec_sha, phash, fid_2, None, time.time(), b_hash, tags, description),
                )

    # Assert get_tasks on subsequent cycle returns 0 tasks (no infinite loop)
    tasks_next_cycle = await get_tasks(db)
    assert len(tasks_next_cycle) == 0


@pytest.mark.asyncio
async def test_secondary_file_id_bad_file_handling(isolated_test_db):
    """Test that corrupted files with duplicate hashes record secondary file_ids and avoid re-fetch loops."""
    db = isolated_test_db

    sha_corrupt = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    fid_bad_1 = "FID_BAD_001"
    fid_bad_2 = "FID_BAD_002"

    async with db_transaction(db):
        # Insert post with fid_bad_1 and post with fid_bad_2
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (2001, 'b', '2000', 1, ?, ?)",
            (json.dumps({"file_id": fid_bad_1, "type": "photo"}), time.time()),
        )
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (2002, 'b', '2000', 1, ?, ?)",
            (json.dumps({"file_id": fid_bad_2, "type": "photo"}), time.time()),
        )

        # Primary bad file save
        await db.execute(
            "INSERT INTO FileRegistry (sha256, file_id, file_type, tags, created_at) VALUES (?, ?, 'photo', 'error', ?)",
            (sha_corrupt, fid_bad_1, time.time()),
        )

    # Save secondary bad file
    async with db_transaction(db):
        async with db.execute("UPDATE FileRegistry SET tags='error' WHERE file_id=?", (fid_bad_2,)) as cursor:
            updated_rows = cursor.rowcount
        if updated_rows == 0:
            async with db.execute("SELECT file_id FROM FileRegistry WHERE sha256 = ?", (sha_corrupt,)) as cursor:
                existing_sha_row = await cursor.fetchone()
            if existing_sha_row:
                sec_sha = f"{sha_corrupt}_{fid_bad_2}"
                await db.execute(
                    "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, NULL, 'photo', 'error', ?)",
                    (sec_sha, fid_bad_2, time.time()),
                )

    # Verify both exist with error tag
    async with db.execute("SELECT file_id, tags FROM FileRegistry WHERE file_id IN (?, ?)", (fid_bad_1, fid_bad_2)) as cursor:
        rows = await cursor.fetchall()
    assert len(rows) == 2
    assert all(r[1] == "error" for r in rows)

    # Verify gap query returns 0 tasks
    tasks = await get_tasks(db)
    assert len(tasks) == 0


@pytest.mark.asyncio
async def test_secondary_file_id_audio_doc_handling(isolated_test_db):
    """Test that duplicate audio documents preserve both file_ids in FileRegistry."""
    db = isolated_test_db

    sha_audio = "a1b2c3d4e5f67890123456789abcdef0123456789abcdef0123456789abcdef0"
    fid_aud_1 = "FID_AUDIO_001"
    fid_aud_2 = "FID_AUDIO_002"

    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (3001, 'b', '3000', 1, ?, ?)",
            (json.dumps({"file_id": fid_aud_1, "type": "audio"}), time.time()),
        )
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (3002, 'b', '3000', 1, ?, ?)",
            (json.dumps({"file_id": fid_aud_2, "type": "audio"}), time.time()),
        )

        # Primary audio save
        await db.execute(
            "INSERT INTO FileRegistry (sha256, file_id, file_type, tags, created_at) VALUES (?, ?, 'audio', 'audio', ?)",
            (sha_audio, fid_aud_1, time.time()),
        )

    # Secondary audio save
    async with db_transaction(db):
        async with db.execute("UPDATE FileRegistry SET tags='audio', file_type='audio' WHERE file_id=?", (fid_aud_2,)) as cursor:
            updated_rows = cursor.rowcount
        if updated_rows == 0:
            async with db.execute("SELECT file_id FROM FileRegistry WHERE sha256 = ?", (sha_audio,)) as cursor:
                existing_sha_row = await cursor.fetchone()
            if existing_sha_row:
                sec_sha = f"{sha_audio}_{fid_aud_2}"
                await db.execute(
                    "INSERT OR REPLACE INTO FileRegistry (sha256, file_id, thumbnail_id, file_type, tags, created_at) VALUES (?, ?, NULL, 'audio', 'audio', ?)",
                    (sec_sha, fid_aud_2, time.time()),
                )

    # Verify both primary and secondary audio files are stored
    async with db.execute("SELECT file_id, sha256, tags FROM FileRegistry WHERE file_id IN (?, ?)", (fid_aud_1, fid_aud_2)) as cursor:
        rows = await cursor.fetchall()
    assert len(rows) == 2
    fids = {r[0] for r in rows}
    assert fid_aud_1 in fids
    assert fid_aud_2 in fids

    # Verify gap query returns 0 tasks
    tasks = await get_tasks(db)
    assert len(tasks) == 0


@pytest.mark.asyncio
async def test_gap_queries_robustness_on_malformed_and_empty_posts(isolated_test_db):
    """Test that get_tasks handles non-media content, empty content, and various media types gracefully."""
    db = isolated_test_db

    async with db_transaction(db):
        # Post with text only (no media fields)
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (4001, 'b', '4000', 1, ?, ?)",
            (json.dumps({"text": "just plain text post"}), time.time()),
        )
        # Post with empty JSON object
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (4002, 'b', '4000', 1, '{}', ?)",
            (time.time(),),
        )
        # Post with arbitrary non-media JSON
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (4003, 'b', '4000', 1, ?, ?)",
            (json.dumps({"custom_field": 12345}), time.time()),
        )
        # Post with valid document
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (4004, 'b', '4000', 1, ?, ?)",
            (json.dumps({"file_id": "FID_DOC_VALID", "type": "document", "file_name": "test.pdf", "mime_type": "application/pdf"}), time.time()),
        )

    tasks = await get_tasks(db)
    assert len(tasks) == 1
    assert tasks[0]["fid"] == "FID_DOC_VALID"
    assert tasks[0]["fname"] == "test.pdf"
    assert tasks[0]["fmime"] == "application/pdf"


def test_video_like_and_review_worthy_classification():
    from site_tgach.tagging_worker import (
        _is_video_like_media,
        _is_review_worthy_uninspected_media,
    )

    assert _is_video_like_media("video") is True
    assert _is_video_like_media("animation") is True
    assert _is_video_like_media("document", mime_type="video/mp4", filename="clip.bin") is True
    assert _is_video_like_media("document", mime_type="application/octet-stream", filename="slopmaster666.MP4") is True
    assert _is_video_like_media("document", mime_type="application/pdf", filename="doc.pdf") is False
    assert _is_review_worthy_uninspected_media("photo") is True
    assert _is_review_worthy_uninspected_media("document", mime_type="video/webm", filename="x") is True
    assert _is_review_worthy_uninspected_media("document", mime_type="application/zip", filename="a.zip") is False


@pytest.mark.asyncio
async def test_oversized_video_without_thumbnail_marks_too_large_and_queues_modqueue(isolated_test_db):
    """Regression (#637256): >20MB video without thumbnail must enter ModQueue for human review."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from site_tgach import tagging_worker as tw

    db = isolated_test_db
    post_num = 637256
    file_id = "VID_TOO_LARGE_NO_THUMB"
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (?, 'b', ?, 177844294, '{}', ?)",
            (post_num, str(post_num), time.time()),
        )
        await db.execute(
            "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id) VALUES (?, 'video', ?, NULL)",
            (post_num, file_id),
        )

    tw.TEMP_FAILED_FILES.clear()
    calls = {"sleep": 0}

    async def fake_sleep(_sec):
        calls["sleep"] += 1
        if calls["sleep"] >= 2:
            raise asyncio.CancelledError()

    pool_mock = MagicMock()
    pool_mock.get_main_bot.return_value = MagicMock()

    with patch.object(tw, "get_pool", AsyncMock(return_value=db)), \
         patch.object(tw, "global_bot_pool", pool_mock), \
         patch.object(tw, "get_tasks", AsyncMock(side_effect=[[{"fid": file_id, "type": "video", "thumb_id": None, "bot_id": None, "file_size": 25 * 1024 * 1024}], []])), \
         patch.object(tw, "download_file_with_fallback", AsyncMock()) as mock_dl, \
         patch("site_tgach.tagging_worker.asyncio.sleep", side_effect=fake_sleep):
        await tw.tagging_loop()

    mock_dl.assert_not_called()
    async with db.execute("SELECT tags FROM FileRegistry WHERE file_id = ?", (file_id,)) as cur:
        assert (await cur.fetchone())[0] == "error_too_large"
    async with db.execute("SELECT file_id, reason, status, score FROM ModQueue WHERE post_num = ?", (post_num,)) as cur:
        mq_row = await cur.fetchone()
    assert mq_row is not None
    assert mq_row[0] == file_id
    assert "error_too_large" in mq_row[1]
    assert mq_row[2] == "pending"
    assert mq_row[3] >= 0.5


@pytest.mark.asyncio
async def test_oversized_video_preserves_too_large_and_queues_modqueue_when_postfiles_thumb_missing(isolated_test_db):
    """If video hits file_too_big and its PostFiles thumbnail returns not_found, keep error_too_large and enqueue ModQueue."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from site_tgach import tagging_worker as tw

    db = isolated_test_db
    post_num = 637260
    file_id = "VID_TOO_LARGE_BAD_THUMB"
    thumb_id = "THUMB_MISSING_637260"
    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (?, 'b', ?, 177844294, '{}', ?)",
            (post_num, str(post_num), time.time()),
        )
        await db.execute(
            "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id) VALUES (?, 'video', ?, ?)",
            (post_num, file_id, thumb_id),
        )

    tw.TEMP_FAILED_FILES.clear()
    calls = {"sleep": 0}

    async def fake_sleep(_sec):
        calls["sleep"] += 1
        if calls["sleep"] >= 2:
            raise asyncio.CancelledError()

    pool_mock = MagicMock()
    pool_mock.get_main_bot.return_value = MagicMock()
    dl_mock = AsyncMock(side_effect=[
        (None, None, "file_too_big"),
        (None, None, "not_found"),
    ])

    with patch.object(tw, "get_pool", AsyncMock(return_value=db)), \
         patch.object(tw, "global_bot_pool", pool_mock), \
         patch.object(tw, "get_tasks", AsyncMock(side_effect=[[{"fid": file_id, "type": "video", "thumb_id": None, "bot_id": None, "file_size": None}], []])), \
         patch.object(tw, "download_file_with_fallback", dl_mock), \
         patch("site_tgach.tagging_worker.asyncio.sleep", side_effect=fake_sleep):
        await tw.tagging_loop()

    assert [c.args[0] for c in dl_mock.call_args_list] == [file_id, thumb_id]
    async with db.execute("SELECT tags FROM FileRegistry WHERE file_id = ?", (file_id,)) as cur:
        assert (await cur.fetchone())[0] == "error_too_large"
    async with db.execute("SELECT status, reason FROM ModQueue WHERE post_num = ?", (post_num,)) as cur:
        mq_row = await cur.fetchone()
    assert mq_row is not None and mq_row[0] == "pending" and "thumb_status=not_found" in mq_row[1]


@pytest.mark.asyncio
async def test_format_unsupported_video_recovers_via_thumbnail_and_queues_when_no_thumb(isolated_test_db):
    """Regression (#637289): unsupported_format video tries PostFiles thumbnail before marking terminal + ModQueue."""
    import asyncio
    import io
    from PIL import Image
    from unittest.mock import AsyncMock, MagicMock, patch
    from site_tgach import tagging_worker as tw

    db = isolated_test_db
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(100, 150, 200)).save(buf, format="JPEG")
    thumb_jpeg = buf.getvalue()

    post_ok = 637289
    fid_ok = "VID_UNSUPP_WITH_THUMB"
    thumb_ok = "THUMB_OK_637289"
    post_bad = 637290
    fid_bad = "VID_UNSUPP_NO_THUMB"

    async with db_transaction(db):
        for p_num, fid, tid in [(post_ok, fid_ok, thumb_ok), (post_bad, fid_bad, None)]:
            await db.execute(
                "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (?, 'b', ?, 42, '{}', ?)",
                (p_num, str(p_num), time.time()),
            )
            await db.execute(
                "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id) VALUES (?, 'document', ?, ?)",
                (p_num, fid, tid),
            )

    # Case 1: video-as-document with PostFiles thumbnail recovers via thumbnail
    tw.TEMP_FAILED_FILES.clear()
    tw._GLOBAL_API_EXHAUSTED_UNTIL = 0.0
    tw._GLOBAL_API_EXHAUSTED_STREAK = 0
    calls1 = {"sleep": 0}

    async def fake_sleep1(_sec):
        calls1["sleep"] += 1
        if calls1["sleep"] >= 2:
            raise asyncio.CancelledError()

    pool_mock = MagicMock()
    pool_mock.get_main_bot.return_value = MagicMock()

    with patch.object(tw, "get_pool", AsyncMock(return_value=db)), \
         patch.object(tw, "global_bot_pool", pool_mock), \
         patch.object(tw, "get_tasks", AsyncMock(side_effect=[[{"fid": fid_ok, "type": "document", "fname": "slopmaster666.mp4", "fmime": "video/mp4", "thumb_id": None, "bot_id": None}], []])), \
         patch.object(tw, "download_file_with_fallback", AsyncMock(side_effect=[(b"BAD_VIDEO_CONTAINER", None, "ok"), (thumb_jpeg, None, "ok")])), \
         patch.object(tw, "get_neuro_tags", AsyncMock(return_value=json.dumps({"tags": "video, meme", "description": "Мем."}))) as mock_neuro, \
         patch.object(tw, "dispatch_post_tag_moderation", AsyncMock(return_value=(False, False, False))) as mock_mod, \
         patch("site_tgach.tagging_worker.asyncio.sleep", side_effect=fake_sleep1):
        await tw.tagging_loop()

    mock_neuro.assert_awaited_once()
    mock_mod.assert_awaited_once()
    async with db.execute("SELECT tags FROM FileRegistry WHERE file_id = ?", (fid_ok,)) as cur:
        assert (await cur.fetchone())[0] == "video, meme"
    async with db.execute("SELECT COUNT(*) FROM ModQueue WHERE post_num = ?", (post_ok,)) as cur:
        assert (await cur.fetchone())[0] == 0

    # Case 2: video without thumbnail marks format_unsupported AND queues ModQueue (deduped)
    tw.TEMP_FAILED_FILES.clear()
    calls2 = {"sleep": 0}

    async def fake_sleep2(_sec):
        calls2["sleep"] += 1
        if calls2["sleep"] >= 2:
            raise asyncio.CancelledError()

    with patch.object(tw, "get_pool", AsyncMock(return_value=db)), \
         patch.object(tw, "global_bot_pool", pool_mock), \
         patch.object(tw, "get_tasks", AsyncMock(side_effect=[[{"fid": fid_bad, "type": "document", "fname": "broken.mp4", "fmime": "video/mp4", "thumb_id": None, "bot_id": None}], []])), \
         patch.object(tw, "download_file_with_fallback", AsyncMock(return_value=(b"BAD_VIDEO_CONTAINER", None, "ok"))), \
         patch("site_tgach.tagging_worker.asyncio.sleep", side_effect=fake_sleep2):
        await tw.tagging_loop()

    async with db.execute("SELECT tags FROM FileRegistry WHERE file_id = ?", (fid_bad,)) as cur:
        assert (await cur.fetchone())[0] == "format_unsupported"
    async with db.execute("SELECT status, reason FROM ModQueue WHERE post_num = ?", (post_bad,)) as cur:
        mq_row = await cur.fetchone()
    assert mq_row is not None and mq_row[0] == "pending" and "format_unsupported" in mq_row[1]
