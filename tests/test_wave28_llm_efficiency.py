import asyncio
import io
import json
import os
import tempfile
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

import summarize
from common.db_pool import db_transaction
import site_tgach.neuro_moderator as neuro_mod
import site_tgach.tagging_worker as tagger
import site_tgach.vision as vision


@pytest.fixture(autouse=True)
def _reset_wave28_caches():
    summarize._SUMMARY_CACHE.clear()
    summarize._IN_FLIGHT_REQUESTS.clear()
    summarize._USE_CACHE_IN_TESTS = False
    summarize._key_cooldowns.clear()
    summarize._key_model_cooldowns.clear()
    summarize._key_global_cooldowns.clear()
    summarize._provider_cooldowns.clear()
    summarize._model_cooldowns.clear()
    summarize._PROVIDER_LAST_REQUEST_TS.clear()

    vision._VISION_CACHE.clear()
    vision._VISION_IN_FLIGHT.clear()
    vision._USE_CACHE_IN_TESTS = False
    vision._MODEL_503_COOLDOWN.clear()
    vision._MODEL_TRANSIENT_STREAK.clear()
    vision._MODEL_404_COOLDOWN.clear()
    vision._LAST_VISION_CALL_TIME.clear()
    vision._LAST_VISION_MODEL_CALL.clear()
    vision._GLOBAL_GEMINI_LAST_CALL = 0.0
    vision._GLOBAL_GROQ_LAST_CALL = 0.0

    neuro_mod._DEEP_CHECK_CACHE.clear()
    neuro_mod._DEEP_CHECK_IN_FLIGHT.clear()
    neuro_mod._USE_CACHE_IN_TESTS = False
    neuro_mod._GEMINI_MODEL_404_COOLDOWN.clear()
    yield
    summarize._SUMMARY_CACHE.clear()
    summarize._IN_FLIGHT_REQUESTS.clear()
    summarize._USE_CACHE_IN_TESTS = False
    vision._VISION_CACHE.clear()
    vision._VISION_IN_FLIGHT.clear()
    vision._USE_CACHE_IN_TESTS = False
    neuro_mod._DEEP_CHECK_CACHE.clear()
    neuro_mod._DEEP_CHECK_IN_FLIGHT.clear()
    neuro_mod._USE_CACHE_IN_TESTS = False


# =====================================================================
# 1. summarize.py
# =====================================================================


@pytest.mark.asyncio
async def test_summarize_cache_normalizes_whitespace_and_coalesces_inflight():
    summarize._USE_CACHE_IN_TESTS = True
    calls = 0

    async def fake_inner(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return "⚡ <b>Кратко</b>: всё нормально."

    with patch("summarize._summarize_inner", side_effect=fake_inner):
        r1, r2 = await asyncio.gather(
            summarize.dispatch_llm_completion("Суммируй тред  \r\nПравило 1 ", "Пост 1  \r\nПост 2 "),
            summarize.dispatch_llm_completion("Суммируй тред\nПравило 1", "Пост 1\nПост 2"),
        )
        r3 = await summarize.dispatch_llm_completion("Суммируй тред\nПравило 1", "Пост 1  \nПост 2\t")

    assert r1 == r2 == r3 == "⚡ <b>Кратко</b>: всё нормально."
    assert calls == 1


@pytest.mark.asyncio
async def test_summarize_skips_trivial_punctuation_noise_without_llm():
    mock_inner = AsyncMock(return_value="should not run")
    with patch("summarize._summarize_inner", mock_inner):
        for noise in (".", "..", "...", "??", "!", "—", "  ?  "):
            assert await summarize.dispatch_llm_completion("Саммари", noise) == ""
    mock_inner.assert_not_called()

    # Valid short text or persona mode still proceeds
    mock_inner.return_value = "ok"
    with patch("summarize._summarize_inner", mock_inner):
        assert await summarize.dispatch_llm_completion("Саммари", "Тест") == "ok"
        assert await summarize.dispatch_llm_completion("Persona", "??? ", model_preference="persona") == "ok"
    assert mock_inner.call_count == 2


@pytest.mark.asyncio
async def test_summarize_groq_persona_precaps_sys_dump_and_max_tokens():
    """Prevents the 2027-01-02 08:38:11 Groq persona 429 'Request too large' regression."""
    seen: list[dict] = []
    mock_client = AsyncMock()

    async def fake_create(**kwargs):
        seen.append(kwargs)
        choice = MagicMock(finish_reason="stop")
        choice.message.content = '{"reply": true, "text": "коротко и по делу"}'
        return MagicMock(choices=[choice])

    mock_client.chat.completions.create.side_effect = fake_create
    huge_sys = ("Инструкция персоны кириллицей с правилами и примерами. " * 140)
    huge_dump = ("Анон #123456: Длинный кусок обсуждения треда. \n" * 160)

    with patch("summarize.AsyncOpenAI", return_value=mock_client), \
         patch("summarize.groq_pool.get_all_active_tokens", return_value=["gsk-1"]), \
         patch("summarize.google_pool.get_all_active_tokens", return_value=[]), \
         patch("summarize.agentrouter_pool.get_all_active_tokens", return_value=[]):
        res = await summarize._summarize_inner(huge_sys, huge_dump, model_preference="persona")

    assert "коротко и по делу" in res
    assert len(seen) == 1
    sys_sent = seen[0]["messages"][0]["content"]
    dump_sent = seen[0]["messages"][1]["content"]
    assert len(sys_sent) <= 4500
    assert len(sys_sent) + len(dump_sent) <= 7200
    assert seen[0]["max_tokens"] <= 2048


# =====================================================================
# 2. site_tgach/vision.py
# =====================================================================


@pytest.mark.asyncio
async def test_prepare_image_for_analysis_skips_reencode_for_compact_jpeg():
    img = Image.new("RGB", (640, 480), color=(12, 34, 56))
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
        img.save(tf, format="JPEG", quality=85)
        tmp_path = tf.name
    try:
        raw_disk = open(tmp_path, "rb").read()
        out_bytes, err = await vision.prepare_image_for_analysis(tmp_path)
        assert err is None
        assert out_bytes == raw_disk
    finally:
        os.remove(tmp_path)


@pytest.mark.asyncio
async def test_vision_cache_coalescing_and_no_error_caching():
    vision._USE_CACHE_IN_TESTS = True
    payload = json.dumps({"tags": "cat, meme", "description": "Кот сидит."}, ensure_ascii=False)
    calls = 0

    async def fake_gemini(**kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return payload, "stop"

    with patch("site_tgach.vision.prepare_image_for_analysis", AsyncMock(return_value=(b"\xff\xd8\xff\xe0FAKEJPEG", None))), \
         patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["gk1"]), \
         patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=[]), \
         patch("site_tgach.vision._call_gemini_native", side_effect=fake_gemini):
        r1, r2 = await asyncio.gather(
            vision.describe_image("/tmp/a.jpg", source="TAGGER"),
            vision.describe_image("/tmp/b.jpg", source="TAGGER"),
        )
        r3 = await vision.describe_image("/tmp/c.jpg", source="TAGGER")

    assert r1 == r2 == r3 == payload
    assert calls == 1

    # Transient exhaustion must NEVER be cached
    vision._VISION_CACHE.clear()
    with patch("site_tgach.vision.prepare_image_for_analysis", AsyncMock(return_value=(b"\xff\xd8\xff\xe0ERR", None))), \
         patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=[]), \
         patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=[]):
        err_res = await vision.describe_image("/tmp/err.jpg", source="TAGGER")
    assert err_res == "error_api_exhausted"
    assert len(vision._VISION_CACHE) == 0


@pytest.mark.asyncio
async def test_vision_rejects_reasoning_leak_and_recovers_on_next_model():
    leak_unstructured = "The user wants a concise description of the image in Russian. * Content: a cat."
    clean_json = json.dumps({"tags": "cat, indoors", "description": "Кот в комнате."})

    with patch("site_tgach.vision.prepare_image_for_analysis", AsyncMock(return_value=(b"\xff\xd8\xff\xe0IMG", None))), \
         patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["gk1"]), \
         patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=[]), \
         patch(
             "site_tgach.vision._call_gemini_native",
             AsyncMock(side_effect=[(leak_unstructured, "stop"), (clean_json, "stop")]),
         ):
        res = await vision.describe_image("/tmp/leak.jpg", source="TAGGER")

    parsed = json.loads(res)
    assert parsed["tags"] == "cat, indoors"
    assert "user wants" not in parsed["description"].lower()


@pytest.mark.asyncio
async def test_vision_groq_reuses_in_memory_bytes_when_first_file_fails():
    valid_buf = io.BytesIO()
    Image.new("RGB", (800, 600), color=(200, 50, 50)).save(valid_buf, format="JPEG")
    valid_jpeg = valid_buf.getvalue()

    seen_src_types: list[type] = []
    orig_prep = vision.prepare_image_for_groq

    def spy_prep(src, max_size=640):
        seen_src_types.append(type(src))
        return orig_prep(src, max_size)

    mock_client = AsyncMock()
    choice = MagicMock(finish_reason="stop")
    choice.message.content = json.dumps({"tags": "red, square", "description": "Красный квадрат."})
    mock_client.chat.completions.create.return_value = MagicMock(choices=[choice])

    with patch("site_tgach.vision.prepare_image_for_analysis", AsyncMock(side_effect=[(None, "bad"), (valid_jpeg, None)])), \
         patch("site_tgach.vision.prepare_image_for_groq", side_effect=spy_prep), \
         patch("site_tgach.vision.detect_high_skin_ratio", return_value=True), \
         patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=[]), \
         patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=["q1"]), \
         patch("site_tgach.vision.AsyncOpenAI", return_value=mock_client):
        res = await vision.describe_image(["/tmp/missing.jpg", "/tmp/valid.jpg"], source="TAGGER")

    assert json.loads(res)["tags"] == "red, square"
    assert seen_src_types == [bytes]


# =====================================================================
# 3. site_tgach/neuro_moderator.py
# =====================================================================


@pytest.mark.asyncio
async def test_neuromod_shares_keepalive_http_client():
    c1_ctx = neuro_mod._get_neuromod_http_client(None)
    c2_ctx = neuro_mod._get_neuromod_http_client(None)
    async with c1_ctx as c1, c2_ctx as c2:
        assert c1 is c2
    await c1.aclose()


@pytest.mark.asyncio
async def test_deep_check_cache_coalesces_vlm_but_still_runs_moderation():
    neuro_mod._USE_CACHE_IN_TESTS = True
    verdict = {
        "visual_style": "anime",
        "content_context": "2d_art_or_cartoon",
        "subject_age_visual": "adult",
        "is_nsfw": False,
        "is_real_human_gore": False,
        "nudity_level": "none",
        "safety_flags": [],
        "description": "Безопасный арт.",
    }
    ai_calls = 0

    async def fake_ai(_messages):
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.03)
        return verdict

    mock_db = MagicMock()
    mock_cur = AsyncMock()
    mock_cur.fetchone = AsyncMock(return_value=None)
    mock_cur.__aenter__ = AsyncMock(return_value=mock_cur)
    mock_cur.__aexit__ = AsyncMock(return_value=False)
    mock_db.execute = MagicMock(return_value=mock_cur)

    mock_restore = AsyncMock()
    with patch("site_tgach.neuro_moderator._safe_groq_json", side_effect=fake_ai), \
         patch("common.database.get_pool", AsyncMock(return_value=mock_db)), \
         patch("site_tgach.neuro_moderator._restore_temp_deepcheck_shadow", mock_restore):
        await asyncio.gather(
            neuro_mod._run_deep_check_impl(b"SAME_IMAGE_BYTES", "FID_1"),
            neuro_mod._run_deep_check_impl(b"SAME_IMAGE_BYTES", "FID_2"),
        )
        await neuro_mod._run_deep_check_impl(b"SAME_IMAGE_BYTES", "FID_3")

    assert ai_calls == 1
    assert mock_restore.await_count == 3


@pytest.mark.asyncio
async def test_deep_check_does_not_cache_none_failure():
    neuro_mod._USE_CACHE_IN_TESTS = True
    mock_db = MagicMock()
    mock_cur = AsyncMock()
    mock_cur.fetchone = AsyncMock(return_value=None)
    mock_cur.__aenter__ = AsyncMock(return_value=mock_cur)
    mock_cur.__aexit__ = AsyncMock(return_value=False)
    mock_db.execute = MagicMock(return_value=mock_cur)

    with patch("site_tgach.neuro_moderator._safe_groq_json", AsyncMock(return_value=None)) as mock_ai, \
         patch("common.database.get_pool", AsyncMock(return_value=mock_db)), \
         patch("site_tgach.neuro_moderator.apply_auto_censure", AsyncMock(return_value=[])), \
         patch("extreme_defense_engine.send_safety_review_to_admins", AsyncMock()):
        await neuro_mod._run_deep_check_impl(b"TRANSIENT_FAIL", "FID_FAIL_1")
        assert len(neuro_mod._DEEP_CHECK_CACHE) == 0
        await neuro_mod._run_deep_check_impl(b"TRANSIENT_FAIL", "FID_FAIL_2")
    assert mock_ai.await_count == 2


# =====================================================================
# 4. site_tgach/tagging_worker.py
# =====================================================================


@pytest.mark.asyncio
async def test_tagger_download_skips_mirrors_when_file_too_big():
    bot1 = MagicMock(id=1, token="1:t")
    bot1.get_file = AsyncMock(return_value=MagicMock(file_path="big.mp4", file_size=25 * 1024 * 1024))
    pool = MagicMock()
    pool.get_download_candidates.return_value = [bot1]
    mock_mirrors = AsyncMock(return_value={"catbox": "https://files.catbox.moe/big.mp4"})

    with patch("site_tgach.tagging_worker.global_bot_pool", pool), \
         patch("common.database.get_file_mirrors", mock_mirrors):
        data, _bot, status = await tagger.download_file_with_fallback("BAAC_BIG", primary_bot=bot1)

    assert data is None
    assert status == "file_too_big"
    mock_mirrors.assert_not_called()


@pytest.mark.asyncio
async def test_safe_http_download_bytes_enforces_size_limit():
    class _FakeStreamResp:
        def __init__(self, status_code, headers, chunks):
            self.status_code = status_code
            self.headers = headers
            self._chunks = chunks

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_bytes(self, chunk_size=65536):
            for c in self._chunks:
                yield c

    class _FakeClient:
        def __init__(self, resp):
            self._resp = resp

        def stream(self, method, url):
            return self._resp

    # Content-Length header exceeds limit -> aborts before reading chunks
    resp_cl = _FakeStreamResp(200, {"content-length": "500"}, [b"x" * 10])
    assert await tagger._safe_http_download_bytes(_FakeClient(resp_cl), "https://example.com/a", max_bytes=100) is None

    # No Content-Length header, streamed body exceeds limit
    resp_stream = _FakeStreamResp(200, {}, [b"a" * 60, b"b" * 60])
    assert await tagger._safe_http_download_bytes(_FakeClient(resp_stream), "https://example.com/b", max_bytes=100) is None

    # Within limit succeeds
    resp_ok = _FakeStreamResp(200, {"content-length": "10"}, [b"hello", b"world"])
    assert await tagger._safe_http_download_bytes(_FakeClient(resp_ok), "https://example.com/c", max_bytes=100) == b"helloworld"


@pytest.mark.asyncio
async def test_tagger_pre_download_reuse_via_media_reposts_banned_hash_and_leak_guard(isolated_test_db):
    db = isolated_test_db
    now = time.time()
    sha_ok = "a" * 64
    sha_ban = "b" * 64
    sha_leak = "c" * 64

    async with db_transaction(db):
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) "
            "VALUES (5001, 'b', '5001', 1, '{}', ?)",
            (now,),
        )
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) "
            "VALUES (5002, 'b', '5002', 1, '{}', ?)",
            (now,),
        )
        await db.execute(
            "INSERT INTO FileRegistry (sha256, phash, blurhash, file_id, file_type, created_at, tags, description) "
            "VALUES (?, 'phash_ok', 'blur_ok', 'FID_ORIG', 'photo', ?, 'cat, cute, indoors', 'Кот')",
            (sha_ok, now),
        )
        await db.execute(
            "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (5001, 'photo', 'FID_ORIG')"
        )
        await db.execute(
            "INSERT INTO MediaReposts (board_id, file_unique_id, times, first_post_num, first_seen) "
            "VALUES ('b', 'FUID_CAT', 3, 5001, ?)",
            (now,),
        )
        # Banned hash fixture
        await db.execute(
            "INSERT INTO FileRegistry (sha256, phash, file_id, file_type, created_at, tags) "
            "VALUES (?, 'phash_b', 'FID_BAN_ORIG', 'photo', ?, 'safety_rejected')",
            (sha_ban, now),
        )
        await db.execute(
            "INSERT INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', 'CSAM: test')",
            (sha_ban,),
        )
        # Reasoning leak fixture must NOT be reused
        await db.execute(
            "INSERT INTO FileRegistry (sha256, phash, file_id, file_type, created_at, tags) "
            "VALUES (?, 'phash_l', 'FID_LEAK_ORIG', 'photo', ?, 'The user wants a concise description.')",
            (sha_leak, now),
        )
        await db.execute(
            "INSERT INTO PostFiles (post_num, file_type, original_file_id) VALUES (5002, 'photo', 'FID_LEAK_ORIG')"
        )
        await db.execute(
            "INSERT INTO MediaReposts (board_id, file_unique_id, times, first_post_num, first_seen) "
            "VALUES ('b', 'FUID_LEAK', 2, 5002, ?)",
            (now,),
        )
        # Gap post with file_unique_id
        await db.execute(
            "INSERT INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp) "
            "VALUES (5003, 'b', '5003', 1, ?, ?)",
            (json.dumps({"file_id": "FID_GAP_FUID", "type": "photo", "file_unique_id": "FUID_CAT"}), now),
        )

    # get_tasks extracts file_unique_id
    tasks = await tagger.get_tasks(db, limit=10)
    assert any(t["fid"] == "FID_GAP_FUID" and t.get("file_unique_id") == "FUID_CAT" for t in tasks)

    # Reuse via MediaReposts(file_unique_id) copies tags + phash + blurhash (no infinite loop!)
    reused = await tagger._try_reuse_cached_verdict_before_download(
        db, file_id="FID_GAP_FUID", thumb_id=None, file_type="photo", file_unique_id="FUID_CAT"
    )
    assert reused is True
    async with db.execute(
        "SELECT tags, description, phash, blurhash FROM FileRegistry WHERE file_id = 'FID_GAP_FUID'"
    ) as cur:
        row = await cur.fetchone()
    assert row == ("cat, cute, indoors", "Кот", "phash_ok", "blur_ok")
    # Must NOT be picked up again by get_tasks
    assert not any(t["fid"] == "FID_GAP_FUID" for t in await tagger.get_tasks(db, limit=10))

    # BannedHashes hit marks safety_rejected without downloading
    banned_reused = await tagger._try_reuse_cached_verdict_before_download(
        db, file_id="FID_BAN_ORIG", thumb_id=None, file_type="photo"
    )
    assert banned_reused is True

    # Reasoning-leak tag is refused
    leak_reused = await tagger._try_reuse_cached_verdict_before_download(
        db, file_id="FID_LEAK_NEW", thumb_id=None, file_type="photo", file_unique_id="FUID_LEAK"
    )
    assert leak_reused is False
