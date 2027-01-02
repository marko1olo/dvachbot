import asyncio
import json
import subprocess
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import site_tgach.main as site_main
from site_tgach import tagging_worker as tw


@pytest.mark.asyncio
async def test_set_user_incognito_status_refreshes_pool_after_safe_begin_immediate(isolated_test_db):
    """After safe_begin_immediate recycles a broken pooled connection, queries and commit must use the fresh connection."""
    stale_db = MagicMock()
    stale_db.execute = AsyncMock(side_effect=AssertionError("Must not reuse stale connection after safe_begin_immediate"))

    fresh_db = isolated_test_db
    user_id = 777001

    pool_calls = 0

    async def _get_pool_seq():
        nonlocal pool_calls
        pool_calls += 1
        return stale_db if pool_calls == 1 else fresh_db

    async def _recycle_and_begin(db_arg):
        assert db_arg is stale_db
        return await site_main.db_lock.locked() is not None and True

    started_calls = []

    async def _fake_safe_begin(db_arg):
        assert db_arg is stale_db
        started_calls.append("begin")
        return True

    commit_dbs = []

    async def _fake_safe_commit(db_arg, started=True):
        commit_dbs.append((db_arg, started))

    rollback_dbs = []

    async def _fake_safe_rollback(db_arg, started=True):
        rollback_dbs.append((db_arg, started))

    with (
        patch("site_tgach.main.get_pool", side_effect=_get_pool_seq),
        patch("common.db_pool.safe_begin_immediate", side_effect=_fake_safe_begin),
        patch("common.db_pool.safe_commit", side_effect=_fake_safe_commit),
        patch("common.db_pool.safe_rollback", side_effect=_fake_safe_rollback),
    ):
        res = await site_main.set_user_incognito_status(user_id, True)

    assert res is True
    assert pool_calls == 2
    assert started_calls == ["begin"]
    assert commit_dbs == [(fresh_db, True)]
    assert rollback_dbs == []
    stale_db.execute.assert_not_called()

    async with fresh_db.execute(
        "SELECT is_isolated FROM Users WHERE user_id = ?", (user_id,)
    ) as cur:
        row = await cur.fetchone()
    assert row is not None and row[0] == 1


@pytest.mark.asyncio
async def test_set_user_incognito_status_passes_started_false_when_nested():
    """When safe_begin_immediate returns False (nested tx), safe_commit receives started=False."""
    db_mock = MagicMock()
    cur_mock = MagicMock()
    cur_mock.rowcount = 1
    db_mock.execute = AsyncMock(return_value=cur_mock)
    commit_mock = AsyncMock()
    rollback_mock = AsyncMock()

    with (
        patch("site_tgach.main.get_pool", AsyncMock(return_value=db_mock)),
        patch("common.db_pool.safe_begin_immediate", AsyncMock(return_value=False)),
        patch("common.db_pool.safe_commit", commit_mock),
        patch("common.db_pool.safe_rollback", rollback_mock),
    ):
        res = await site_main.set_user_incognito_status(888002, False)

    assert res is False
    commit_mock.assert_awaited_once_with(db_mock, False)
    rollback_mock.assert_not_awaited()


def test_max_tagger_file_size_matches_bot_api_limit():
    assert tw.MAX_TAGGER_FILE_SIZE == tw.MAX_FILE_SIZE_BOT_API == 20 * 1024 * 1024


def test_extract_video_frame_and_cpu_separate_timeout_from_corrupt():
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64

    # Timeout case: _extract_video_frame_with_meta re-raises when raise_on_timeout=True
    with patch.object(tw.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=8)):
        with pytest.raises(subprocess.TimeoutExpired):
            tw._extract_video_frame_with_meta(fake_mp4, raise_on_timeout=True)

        # Backwards-compatible default returns (None, False)
        assert tw._extract_video_frame_with_meta(fake_mp4) == (None, False)

        # _process_image_cpu_with_meta classifies timeout distinctly from unsupported_format
        res, err, is_sb = tw._process_image_cpu_with_meta(fake_mp4)
        assert res is not None and res[1] is None
        assert err is not None and err.startswith("ffmpeg_timeout:")
        assert "unsupported_format" not in err
        assert is_sb is False

    # Corrupt/non-zero ffmpeg exit case: still reports unsupported_format
    bad_proc = MagicMock(returncode=1, stdout=b"", stderr=b"Invalid data")
    with patch.object(tw.subprocess, "run", return_value=bad_proc):
        res_bad, err_bad, is_sb_bad = tw._process_image_cpu_with_meta(fake_mp4)
        assert res_bad is not None and res_bad[1] is None
        assert err_bad is not None and err_bad.startswith("unsupported_format:")
        assert is_sb_bad is False


@pytest.mark.asyncio
async def test_tagging_loop_defers_ffmpeg_timeout_without_terminal_tag(isolated_test_db):
    """A transient ffmpeg timeout must defer retry in TEMP_FAILED_FILES and NOT mark format_unsupported."""
    db = isolated_test_db
    fid_timeout = "VID_FFMPEG_TIMEOUT_W21"
    post_num = 690001
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64

    await db.execute(
        "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) VALUES (?, 'b', ?, 1, '{}', ?)",
        (post_num, str(post_num), time.time()),
    )
    await db.execute(
        "INSERT INTO PostFiles (post_num, file_type, original_file_id, thumbnail_file_id) VALUES (?, 'video', ?, NULL)",
        (post_num, fid_timeout),
    )
    await db.execute(
        "INSERT INTO FileRegistry (sha256, file_id, file_type, tags, created_at) VALUES (?, ?, 'video', NULL, ?)",
        ("sha_timeout_w21", fid_timeout, time.time()),
    )
    await db.commit()

    tw.TEMP_FAILED_FILES.clear()
    calls = {"sleep": 0}

    async def fake_sleep(_sec):
        calls["sleep"] += 1
        if calls["sleep"] >= 2:
            raise asyncio.CancelledError()

    pool_mock = MagicMock()
    pool_mock.get_main_bot.return_value = MagicMock()

    with (
        patch.object(tw, "get_pool", AsyncMock(return_value=db)),
        patch.object(tw, "global_bot_pool", pool_mock),
        patch.object(
            tw,
            "get_tasks",
            AsyncMock(
                side_effect=[
                    [{"fid": fid_timeout, "type": "video", "thumb_id": None, "bot_id": None}],
                    [],
                ]
            ),
        ),
        patch.object(tw, "download_file_with_fallback", AsyncMock(return_value=(fake_mp4, None, "ok"))),
        patch.object(tw.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=8)),
        patch("site_tgach.tagging_worker.asyncio.sleep", side_effect=fake_sleep),
    ):
        await tw.tagging_loop()

    async with db.execute("SELECT tags FROM FileRegistry WHERE file_id = ?", (fid_timeout,)) as cur:
        tag_row = await cur.fetchone()
    assert tag_row is not None and tag_row[0] is None

    async with db.execute("SELECT COUNT(*) FROM ModQueue WHERE post_num = ?", (post_num,)) as cur:
        assert (await cur.fetchone())[0] == 0

    assert fid_timeout in tw.TEMP_FAILED_FILES
    assert tw.TEMP_FAILED_FILES[fid_timeout]["cnt"] == 1
    assert tw.TEMP_FAILED_FILES[fid_timeout]["until"] > time.time() + 100
    tw.TEMP_FAILED_FILES.clear()


@pytest.mark.asyncio
async def test_download_via_bot_accepts_18mb_under_20mb_limit():
    """Files between 15MB and 20MB are now allowed through MAX_TAGGER_FILE_SIZE."""
    bot = MagicMock()
    f_info = MagicMock(file_size=18 * 1024 * 1024, file_path="videos/18mb.mp4")
    bot.get_file = AsyncMock(return_value=f_info)
    bot.download_file = AsyncMock(return_value=b"DATA")

    data, status = await tw._download_via_bot(bot, "VID_18MB")
    assert status == "ok"
    assert data == b"DATA"

    f_info_big = MagicMock(file_size=21 * 1024 * 1024, file_path="videos/21mb.mp4")
    bot.get_file = AsyncMock(return_value=f_info_big)
    data2, status2 = await tw._download_via_bot(bot, "VID_21MB")
    assert status2 == "file_too_big"
    assert data2 is None
