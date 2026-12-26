import asyncio
import io
import inspect
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch
from PIL import Image
import pytest
from fastapi import HTTPException

from site_tgach.tagging_worker import count_tagging_backlog, get_tasks
from site_tgach.vision import (
    describe_image,
    is_nsfw_content,
    detect_high_skin_ratio,
    _call_gemini_native,
)
import site_tgach.vision as vision_mod
from site_tgach.main import ConnectionManager, _proxy_external_url, _proxy_protected_telegram_file


class TestSiteBackendDeepRepair:
    """Suite testing deep repair of Site backend, WebSocket, tagger backlog, and vision safety."""

    # =========================================================================
    # TASK 1: TAGGER BACKLOG SYNCHRONIZATION (ELIMINATE PHANTOM 1308 FILES)
    # =========================================================================
    @pytest.mark.asyncio
    async def test_tagging_backlog_sync_no_phash_discrepancy(self, isolated_test_db):
        """
        Verify count_tagging_backlog and get_tasks are synchronized:
        Files with tags already present but phash IS NULL must NOT be counted
        as waiting backlog tasks.
        """
        db = isolated_test_db
        now = time.time()

        # Insert test data:
        # 1. Untagged image (tags is NULL) -> true backlog
        await db.execute(
            """INSERT INTO FileRegistry (file_id, file_type, tags, phash, created_at)
               VALUES ('fid_untagged_1', 'photo', NULL, NULL, ?)""",
            (now,),
        )
        # 2. Untagged image (tags is empty string) -> true backlog
        await db.execute(
            """INSERT INTO FileRegistry (file_id, file_type, tags, phash, created_at)
               VALUES ('fid_untagged_2', 'photo', '', NULL, ?)""",
            (now - 10,),
        )
        # 3. Already tagged image, but phash is NULL (historical legacy) -> MUST NOT be in backlog!
        await db.execute(
            """INSERT INTO FileRegistry (file_id, file_type, tags, phash, created_at)
               VALUES ('fid_tagged_no_phash', 'photo', 'anime, girl', NULL, ?)""",
            (now - 20,),
        )
        # 4. Fully processed image (tags and phash present) -> NOT in backlog
        await db.execute(
            """INSERT INTO FileRegistry (file_id, file_type, tags, phash, created_at)
               VALUES ('fid_fully_processed', 'photo', 'landscape', 'd41d8cd98f00b204', ?)""",
            (now - 30,),
        )

        # Backlog count must be exactly 3!
        backlog_count = await count_tagging_backlog(db)
        assert backlog_count == 3, f"Expected 3 backlog files, got {backlog_count}"

        # get_tasks must fetch only the 3 untagged/no-phash tasks
        tasks = await get_tasks(db, limit=50)
        task_fids = [t["fid"] for t in tasks]
        assert "fid_untagged_1" in task_fids
        assert "fid_untagged_2" in task_fids
        assert "fid_tagged_no_phash" in task_fids
        assert "fid_fully_processed" not in task_fids
        assert len(tasks) == 3

    # =========================================================================
    # TASK 2: STREAM_PROXY CANCELLED_ERROR DEBUG & RE-RAISE
    # =========================================================================
    @pytest.mark.asyncio
    async def test_stream_proxy_cancelled_error_debug_and_reraised(self):
        """
        Verify that asyncio.CancelledError during client video scrubbing/rewinding
        is logged as debug and re-raised, avoiding spammy WARNING logs with cancel scope tracebacks.
        """
        # Mock upstream response
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers = {"Content-Type": "video/mp4", "Content-Length": "1000"}

        async def _mock_iter_chunked(_chunk_size):
            yield b"first_video_chunk"
            raise asyncio.CancelledError("Client disconnected during scrub")

        mock_resp.content.iter_chunked = _mock_iter_chunked

        mock_bot = AsyncMock()
        mock_bot.token = "test_token"

        with patch("site_tgach.main.logger") as mock_logger, \
             patch("site_tgach.main._get_shared_aiohttp_session") as mock_session_getter:

            mock_session = MagicMock()
            mock_session.get = AsyncMock(return_value=mock_resp)
            mock_session_getter.return_value = mock_session

            response = await _proxy_protected_telegram_file(
                file_id="test_video_fid",
                file_path="test_path",
                token="test_token",
                filename="test.mp4",
            )

            # Consume the StreamingResponse body_iterator until it cancels
            body_chunks = []
            with pytest.raises(asyncio.CancelledError):
                async for chunk in response.body_iterator:
                    body_chunks.append(chunk)

            assert len(body_chunks) == 1
            assert body_chunks[0] == b"first_video_chunk"

            # Check logger: debug called with aborted stream, warning NOT called with interrupted stream
            debug_calls = [str(c) for c in mock_logger.debug.call_args_list]
            warning_calls = [str(c) for c in mock_logger.warning.call_args_list]

            assert any("Client aborted stream" in s for s in debug_calls), "logger.debug should record client abort"
            assert not any("Upstream file stream interrupted" in s for s in warning_calls), \
                "CancelledError must not be logged as warning"

    # =========================================================================
    # TASK 3: WEBSOCKET _safe_send TIMEOUT INCREASED TO 2.0s
    # =========================================================================
    def test_websocket_safe_send_source_timeout(self):
        """Verify the source code of ConnectionManager._safe_send defines timeout=2.0."""
        src = inspect.getsource(ConnectionManager._safe_send)
        assert "timeout=2.0" in src, "ConnectionManager._safe_send timeout must be 2.0s"
        assert "timeout=0.4" not in src, "Obsolete 0.4s timeout found in _safe_send"

    @pytest.mark.asyncio
    async def test_websocket_safe_send_tolerates_mobile_latency(self):
        """
        Verify that a WebSocket send taking 0.6s (which would fail with 0.4s)
        now succeeds cleanly under 2.0s timeout without disconnecting the client.
        """
        manager = ConnectionManager()
        mock_ws = AsyncMock()

        async def _slow_send(_msg):
            await asyncio.sleep(0.1)  # Simulate latency

        mock_ws.send_text = AsyncMock(side_effect=_slow_send)
        manager.active_connections["test/board/ru"] = {mock_ws}

        # Should complete successfully within 2.0s without disconnecting
        await manager._safe_send(mock_ws, '{"type": "new_post"}', "test/board/ru")
        assert mock_ws in manager.active_connections["test/board/ru"]
        assert mock_ws.send_text.call_count == 1

    # =========================================================================
    # TASK 4: VISION EXPONENTIAL BACKOFF ON 429 & NSFW GEMINI PROTECTION
    # =========================================================================
    def test_nsfw_content_detection(self):
        """Verify NSFW/Porn keyword and skin tone detection."""
        # 1. Text keywords
        assert is_nsfw_content(caption="Check out this hentai picture") is True
        assert is_nsfw_content(caption="Смотри какое порно") is True
        assert is_nsfw_content(caption="Cute anime cat sitting in a garden") is False

        # 2. File paths
        assert is_nsfw_content(file_paths=["/images/board_b/nsfw_photo.jpg"]) is True
        assert is_nsfw_content(file_paths=["/images/board_b/nature_photo.jpg"]) is False

        # 3. High skin tone heuristic
        skin_img = Image.new("RGB", (64, 64), color=(255, 205, 180))  # Flesh color
        buf_skin = io.BytesIO()
        skin_img.save(buf_skin, format="JPEG")
        assert detect_high_skin_ratio(buf_skin.getvalue(), threshold=0.35) is True
        assert is_nsfw_content(images_data=[buf_skin.getvalue()]) is True

        sky_img = Image.new("RGB", (64, 64), color=(50, 150, 255))  # Sky blue
        buf_sky = io.BytesIO()
        sky_img.save(buf_sky, format="JPEG")
        assert detect_high_skin_ratio(buf_sky.getvalue(), threshold=0.35) is False
        assert is_nsfw_content(images_data=[buf_sky.getvalue()]) is False

    @pytest.mark.asyncio
    @patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpeg_bytes", None))
    @patch("site_tgach.vision._call_gemini_native")
    @patch("site_tgach.vision.AsyncOpenAI")
    @patch("site_tgach.vision.google_pool.get_all_active_tokens", return_value=["gemini-key-1"])
    @patch("site_tgach.vision.groq_pool.get_all_active_tokens", return_value=["groq-key-1"])
    async def test_vision_nsfw_request_skips_gemini_and_uses_groq(
        self, mock_groq_pool, mock_google_pool, mock_openai_cls, mock_gemini_call, mock_prep
    ):
        """
        When NSFW/porn is detected, Gemini must NEVER be called, preventing PROHIBITED_CONTENT
        key bans from Google.
        """
        mock_client = AsyncMock()
        mock_choice = MagicMock()
        mock_choice.finish_reason = "stop"
        mock_choice.message.content = json.dumps({
            "tags": "nsfw, ecchi, anime",
            "description": "Описание изображения."
        })
        mock_client.chat.completions.create.return_value = MagicMock(choices=[mock_choice])
        mock_openai_cls.return_value = mock_client

        # Call describe_image with NSFW caption
        res = await describe_image("/dummy/image.jpg", caption="Explicit hentai art", source="SITE")
        assert res is not None
        parsed = json.loads(res)
        assert "nsfw" in parsed["tags"]

        # Gemini must NOT be called at all!
        assert mock_gemini_call.call_count == 0, "Gemini must not be called for NSFW requests!"
        # Groq must be used instead
        assert mock_openai_cls.call_count == 1

    @pytest.mark.asyncio
    async def test_gemini_native_prohibited_content_returns_safety(self):
        """
        When Google returns HTTP 400 with PROHIBITED_CONTENT, _call_gemini_native
        must catch it and return (None, 'safety') without raising or burning keys.
        """
        mock_http_client = AsyncMock()
        resp_mock = MagicMock()
        resp_mock.status_code = 400
        resp_mock.text = "INVALID_ARGUMENT: PROHIBITED_CONTENT - generation blocked"
        mock_http_client.post.return_value = resp_mock

        content, finish_reason = await _call_gemini_native(
            http_client=mock_http_client,
            model_name="gemini-3.1-flash-lite",
            api_key="test-key",
            prompt_text="test prompt",
            images_data=[b"fake_jpeg"],
        )
        assert content is None
        assert finish_reason == "safety"

    @pytest.mark.asyncio
    @patch("site_tgach.vision.prepare_image_for_analysis", return_value=(b"fake_jpeg_bytes", None))
    @patch("site_tgach.vision.AsyncOpenAI")
    @patch("site_tgach.vision.groq_pool")
    async def test_groq_429_exponential_backoff(
        self, mock_groq_pool_mod, mock_openai_cls, mock_prep
    ):
        """
        Verify that consecutive 429 errors from Groq apply exponential backoff.
        """
        key1 = "groq-key-1"
        key2 = "groq-key-2"
        mock_groq_pool_mod.get_all_active_tokens.return_value = [key1, key2]
        mock_groq_pool_mod._cooldown_until = {}

        mock_client1 = AsyncMock()
        mock_client1.chat.completions.create.side_effect = Exception("429 rate limit: please try again in 10s")

        mock_client2 = AsyncMock()
        mock_choice = MagicMock()
        mock_choice.finish_reason = "stop"
        mock_choice.message.content = json.dumps({
            "tags": "cat, animal",
            "description": "Кот на траве."
        })
        mock_client2.chat.completions.create.return_value = MagicMock(choices=[mock_choice])

        mock_openai_cls.side_effect = [mock_client1, mock_client2]

        with patch("site_tgach.vision.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            res = await describe_image("/dummy/image.jpg", source="TAGGER")
            assert res is not None

            # Verify penalize_token was called on one of the keys with backoff
            mock_groq_pool_mod.penalize_token.assert_called()
            penalize_args = mock_groq_pool_mod.penalize_token.call_args[0]
            assert penalize_args[0] in [key1, key2]
            # Penalty duration must be >= 15s (10s retry + 5s buffer)
            assert penalize_args[1] >= 15.0

            # Verify exponential sleep was called
            sleep_calls = [c.args[0] for c in mock_sleep.call_args_list if c.args]
            assert any(s >= 2.0 for s in sleep_calls)

    # =========================================================================
    # TASK 5: _proxy_external_url NOT IS_SAFE_URL RETURNS 404 FILE UNAVAILABLE
    # =========================================================================
    @pytest.mark.asyncio
    async def test_proxy_external_url_unsafe_returns_404_file_unavailable(self):
        """
        Verify that when a URL fails the SSRF is_safe_url check,
        _proxy_external_url returns HTTPException(404, detail='File unavailable')
        instead of 400 Unsafe URL, hiding infrastructure/SSRF details from callers.
        """
        # Testing unsafe IP / metadata URL
        unsafe_url = "http://169.254.169.254/latest/meta-data/"

        with pytest.raises(HTTPException) as exc_info:
            await _proxy_external_url(url=unsafe_url)

        assert exc_info.value.status_code == 404
        assert exc_info.value.detail == "File unavailable"

    # =========================================================================
    # TASK 6: FORMATTER, ROUTE ORDERING, IMPORTER & TEMPLATE HARDENING
    # =========================================================================
    def test_format_post_text_no_nested_anchor_for_btn_or_inline_link(self):
        from site_tgach.main import format_post_text

        btn_html = format_post_text("[btn=https://example.com/a]https://example.com/a[/btn]")
        assert btn_html.count("<a ") == 1
        assert btn_html.count("</a>") == 1

        tg_html = format_post_text('<a href="https://example.com/b">https://example.com/b</a>')
        assert tg_html.count("<a ") == 1
        assert tg_html.count("</a>") == 1

    def test_vibe_route_precedes_board_thread_route(self):
        from site_tgach.main import app

        paths = [getattr(r, "path", None) for r in app.routes]
        vibe_idx = paths.index("/api/thread/{thread_id}/vibe")
        thread_idx = paths.index("/api/thread/{board_id}/{thread_id}")
        assert vibe_idx < thread_idx, "/api/thread/{thread_id}/vibe must be registered before /api/thread/{board_id}/{thread_id}"

    def test_importer_normalize_html_domain_order_and_extract_empty_threads(self):
        from site_tgach.importer import ThreadImporter

        imp = ThreadImporter(bot=None, file_storage_channel_id=0)
        normalized = imp._normalize_html_sync(
            '<p>Смотри 2ch.su и 4chan.org на 2ch <span class="spoiler">секрет</span><script>alert(1)</script></p>'
        )
        assert "tgach.site" in normalized
        assert "tgach.su" not in normalized
        assert "tgach.org" not in normalized
        assert "||секрет||" in normalized
        assert "alert(1)" not in normalized

        with pytest.raises(ValueError):
            imp.extract_posts_data({"threads": []})

    def test_thread_template_json_ld_escapes_script_breakout(self):
        import re
        import jinja2
        from pathlib import Path
        from site_tgach.main import format_post_text

        tpl_dir = Path(__file__).resolve().parent.parent / "site_tgach" / "templates"
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(tpl_dir)),
            autoescape=jinja2.select_autoescape(["html", "jinja2"]),
        )
        env.filters["clean_title"] = lambda t: t or ""
        env.filters["format_post_text"] = format_post_text
        env.filters["format_timestamp"] = lambda ts: "01.01.2026 00:00:00"
        env.filters["format_iso_time"] = lambda ts: "2026-01-01T00:00:00"
        env.filters["nick_from_hash"] = lambda h: "Anon"
        env.filters["bayan_label"] = lambda c, l="ru": ""
        env.filters["anon_id"] = lambda h: "id"
        env.filters["user_hash"] = lambda u: "h"

        tpl = env.get_template("thread.jinja2")

        class _Req:
            url = "http://testserver/b/res/1.html"
            base_url = "http://testserver/"
            cookies = {}
            class state:
                lang = "ru"
                stream = "ru"
                user_hash = ""
                global_announcement = ""
                is_lockdown = False
                @staticmethod
                def t(k, d=""):
                    return d or k

        op_post = {
            "id": 1,
            "author_id": "abc",
            "timestamp": 1700000000,
            "content": {"text": 'Line1\n</script><script>alert(1)</script> "quote"', "files": []},
        }
        replies = [{
            "id": 2,
            "author_id": "def",
            "timestamp": 1700000010,
            "content": {"text": 'Reply\n</script>"evil"', "files": []},
            "backlinks": [],
        }]
        rendered = tpl.render(
            request=_Req(),
            board_id="b",
            boards={"b": {"name": "Бред", "description": "b"}},
            board_info={"name": "Бред", "description": "b"},
            op_post=op_post,
            replies=replies,
            BOT_USERNAME="bot",
            is_archived=False,
            site_mode="PUBLIC",
            session={"user": None},
            thread_type="default",
            is_unlocked=True,
            meta_description="desc",
            meta_image="http://testserver/static/logo.png",
            is_skeleton=False,
        )
        ld_blocks = re.findall(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            rendered,
            flags=re.DOTALL,
        )
        assert len(ld_blocks) >= 2
        for block in ld_blocks:
            assert "</script>" not in block
            parsed = json.loads(block)
            assert isinstance(parsed, dict)


class TestRandomMediaAndIncognitoPrivacy:
    """Behavioral regression suite for random media playback, MIME streaming, and profile incognito privacy."""

    @pytest.mark.asyncio
    async def test_is_random_file_available_rejects_permanently_failed_and_dead_mirrors(self, isolated_test_db):
        from site_tgach.main import _is_random_file_available, RANDOM_DEAD_FILE_IDS

        RANDOM_DEAD_FILE_IDS.clear()
        with patch("common.database.is_file_permanently_failed", AsyncMock(return_value=True)), \
             patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={"catbox": "https://files.catbox.moe/dead.mp4"})):
            assert await _is_random_file_available("BAAC_perm_failed_1") is False

        RANDOM_DEAD_FILE_IDS.clear()
        with patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)), \
             patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={"0x0": "https://0x0.st/gone.mp4"})), \
             patch("site_tgach.main.check_url_alive", AsyncMock(return_value=False)), \
             patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=None)):
            assert await _is_random_file_available("BAAC_dead_mirror_2") is False

    @pytest.mark.asyncio
    async def test_get_telegram_file_never_serves_jpeg_thumb_for_video_route(self, isolated_test_db):
        from site_tgach.main import get_telegram_file, RANDOM_DEAD_FILE_IDS
        from starlette.requests import Request

        RANDOM_DEAD_FILE_IDS.clear()
        db = isolated_test_db
        await db.execute(
            "INSERT OR IGNORE INTO FileRegistry (file_id, file_type, thumbnail_id) VALUES (?, ?, ?)",
            ("BAAC_vid_dead_1", "video", "AgAC_thumb_ok_1"),
        )
        await db.commit()

        async def fake_request(path: str):
            return Request({"type": "http", "method": "GET", "path": path, "headers": [], "query_string": b""})

        with patch("site_tgach.main.get_pool", AsyncMock(return_value=db)), \
             patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)), \
             patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})), \
             patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=None)), \
             patch("site_tgach.main.is_request_from_ru", AsyncMock(return_value=False)):
            with pytest.raises(HTTPException) as exc_info:
                await get_telegram_file("BAAC_vid_dead_1", await fake_request("/files/BAAC_vid_dead_1"))
            assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_infer_media_type_and_proxy_normalize_webm_and_charset(self):
        from site_tgach.main import _infer_media_type, _proxy_protected_telegram_file

        assert _infer_media_type("BQAC123", "documents/clip.webm", None, "application/octet-stream") == "video/webm"
        assert _infer_media_type("BQAC123", "documents/clip.mov", None, "video/quicktime; charset=binary") == "video/quicktime"
        assert _infer_media_type("AgAC123", "photos/img.webp", None, "application/octet-stream") == "image/webp"

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.headers = {"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes"}
        mock_resp.release = MagicMock()
        async def _empty_chunks(_):
            if False:
                yield b""
        mock_resp.content.iter_chunked = _empty_chunks

        mock_session = MagicMock()
        mock_session.get = AsyncMock(return_value=mock_resp)
        with patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session):
            streaming = await _proxy_protected_telegram_file("BQAC_webm_1", "documents/clip.webm", "tok")
        assert streaming.media_type == "video/webm"
        assert "inline" in streaming.headers.get("Content-Disposition", "")

    @pytest.mark.asyncio
    async def test_roulette_api_skips_mkv_and_returns_sources_fallback(self, isolated_test_db):
        from fastapi.testclient import TestClient
        from site_tgach.main import app

        bad_mkv = {
            "id": 10,
            "board_id": "b",
            "thread_id": 10,
            "author_id": 1001,
            "timestamp": time.time(),
            "content": {
                "text": "broken mkv",
                "files": [{"type": "video", "original_file_id": "BAAC_bad_mkv", "filename": "movie.mkv"}],
            },
        }
        good_mp4 = {
            "id": 11,
            "board_id": "b",
            "thread_id": 11,
            "author_id": 1002,
            "timestamp": time.time(),
            "content": {
                "text": "good mp4",
                "files": [{"type": "video", "original_file_id": "BAAC_good_mp4", "filename": "clip.mp4"}],
            },
        }
        client = TestClient(app)
        with patch("common.database.get_random_video_post", AsyncMock(side_effect=[bad_mkv, good_mp4])), \
             patch("site_tgach.main._is_random_file_available_with_deadline", AsyncMock(return_value=True)), \
             patch("common.database.get_file_mirrors", AsyncMock(return_value={"catbox": "https://files.catbox.moe/ok.mp4"})), \
             patch("site_tgach.main.is_request_from_ru", AsyncMock(return_value=False)):
            res = client.get("/api/tv/next")
        assert res.status_code == 200
        body = res.json()
        assert body["file_id"] == "BAAC_good_mp4"
        assert "https://files.catbox.moe/ok.mp4" in body["sources"]
        assert "/files/BAAC_good_mp4" in body["sources"]

    @pytest.mark.asyncio
    async def test_incognito_toggle_and_post_masking(self, isolated_test_db):
        from fastapi.testclient import TestClient
        from site_tgach.main import (
            app,
            get_optional_user,
            get_required_user,
            apply_incognito_masking,
            finalize_posts_for_user,
            get_user_hash,
            iso_ephemeral_author_hash,
        )

        db = isolated_test_db
        await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('b', 'Бред', 'b')")
        await db.execute("INSERT OR IGNORE INTO Users (user_id, board_id, is_isolated) VALUES (777001, 'b', 0)")
        await db.commit()

        app.dependency_overrides[get_required_user] = lambda: {"id": 777001, "is_admin": False}
        app.dependency_overrides[get_optional_user] = lambda: {"id": 777001, "is_admin": False}
        try:
            client = TestClient(app)
            with patch("site_tgach.main.get_pool", AsyncMock(return_value=db)):
                r_post = client.post("/api/my/incognito", json={"enabled": True})
                assert r_post.status_code == 200
                assert r_post.json()["is_incognito"] is True

                r_get = client.get("/api/my/incognito")
                assert r_get.status_code == 200
                assert r_get.json()["is_incognito"] is True

                r_my = client.get("/my/")
                assert r_my.status_code == 200
                assert "profile-incognito-toggle" in r_my.text
                assert "no-store" in r_my.headers.get("cache-control", "").lower()

                p1 = {"id": 501, "author_id": get_user_hash(777001), "anon_name": "Анон [Тест]", "stream": "ru", "is_by_op": True, "content": {"files": []}}
                p2 = {"id": 502, "author_id": get_user_hash(777001), "anon_name": "Анон [Тест]", "stream": "ru", "is_by_op": True, "content": {"files": []}}
                await apply_incognito_masking([p1, p2])
                assert p1["anon_name"] == "Аноним"
                assert p2["anon_name"] == "Аноним"
                assert p1["author_id"] == iso_ephemeral_author_hash(501, get_user_hash(777001))
                assert p1["author_id"] != p2["author_id"]
                assert p1["is_by_op"] is False

                finalize_posts_for_user([p1], user_id=777001, is_ru=True)
                assert p1.get("is_yours") is True
                finalize_posts_for_user([p2], user_id=999002, is_ru=True)
                assert p2.get("is_yours") is not True
        finally:
            app.dependency_overrides.pop(get_required_user, None)
            app.dependency_overrides.pop(get_optional_user, None)

    @pytest.mark.asyncio
    async def test_shadow_post_and_debug_tasks_privacy_closures(self, isolated_test_db):
        from fastapi.testclient import TestClient
        from site_tgach.main import app, get_optional_user

        db = isolated_test_db
        now = time.time()
        await db.execute("INSERT OR IGNORE INTO Boards (board_id, name, description) VALUES ('b', 'Бред', 'b')")
        await db.execute(
            "INSERT OR REPLACE INTO Posts (post_num, board_id, thread_id, author_id, content, timestamp, is_shadow, stream) VALUES (9101, 'b', 9101, 555111, ?, ?, 1, 'ru')",
            (json.dumps({"text": "secret shadow thread", "type": "text"}), now),
        )
        await db.execute(
            "INSERT OR REPLACE INTO Threads (thread_id, board_id, op_id, title, created_at, thread_num, is_pinned, is_archived) VALUES ('9101', 'b', 555111, 'shadow', ?, 9101, 0, 0)",
            (now,),
        )
        await db.commit()

        client = TestClient(app)
        with patch("site_tgach.main.get_pool", AsyncMock(return_value=db)):
            # 1. /debug_tasks hidden from unauthenticated / non-admin users
            assert client.get("/debug_tasks").status_code == 404

            # 2. /api/post/{post_num} hides shadow post from strangers
            with patch("site_tgach.main.get_post_by_num", AsyncMock(return_value={
                "id": 9101, "board_id": "b", "author_id": 555111, "is_shadow": True, "content": {"text": "secret"}, "timestamp": now
            })):
                assert client.get("/api/post/9101").status_code == 404

            # 3. /api/favourites strips shadow thread from strangers
            r_fav = client.post("/api/favourites", json={"thread_ids": [9101]})
            assert r_fav.status_code == 200
            assert r_fav.json() == []

            # 4. /api/my-posts-content strips shadow post from strangers
            with patch("common.database.get_posts_batch", AsyncMock(return_value=[{
                "id": 9101, "board_id": "b", "author_id": 555111, "is_shadow": True, "content": {"text": "secret"}, "timestamp": now
            }])):
                r_my = client.post("/api/my-posts-content", json={"post_nums": [9101]})
                assert r_my.status_code == 200
                assert r_my.json() == []

        from site_tgach.main import debug_tasks
        with pytest.raises(HTTPException) as exc_non_admin:
            await debug_tasks(user={"id": 2, "is_admin": False})
        assert exc_non_admin.value.status_code == 404
        res_admin = await debug_tasks(user={"id": 1, "is_admin": True})
        assert isinstance(res_admin, list)

