import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

import site_tgach.main as site_main
from site_tgach.main import (
    NoParsingFilter,
    _VIDEO_THUMB_FAIL_CACHE,
    _VIDEO_THUMB_MAX_DOWNLOAD_BYTES,
    _is_allowed_proxy_domain,
    _proxy_protected_telegram_file,
    _read_capped_response_bytes,
    _serve_telegram_file,
    app,
    get_telegram_file,
)


def _make_request(path: str, method: str = "GET") -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    return Request(scope)


def _make_stream_ctx(status: int, payload: bytes):
    resp = AsyncMock()
    resp.status = status
    resp.headers = {"Content-Type": "video/mp4"}

    async def _iter(_sz):
        if payload:
            yield payload

    resp.content = MagicMock()
    resp.content.iter_chunked = _iter
    resp.read = AsyncMock(return_value=payload)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


@pytest.fixture(autouse=True)
def _clean_video_thumb_fail_cache():
    _VIDEO_THUMB_FAIL_CACHE.clear()
    yield
    _VIDEO_THUMB_FAIL_CACHE.clear()


@pytest.fixture
def _mock_file_env(isolated_test_db):
    with (
        patch("site_tgach.main.get_country_by_ip", AsyncMock(return_value="US")),
        patch("site_tgach.main.get_system_setting", AsyncMock(return_value="false")),
    ):
        yield


# ==============================================================================
# 1. /files/https://<booru_url> ALLOWED_PROXY_DOMAINS + SSRF is_safe_url()
# ==============================================================================
class TestBooruProxyRedirectsAndSSRF:
    @pytest.mark.parametrize(
        "url",
        [
            "https://img4.gelbooru.com/images/18/d8/sample.jpg",
            "https://img2.gelbooru.com/images/aa/bb/sample.png",
            "https://cdn.donmai.us/original/c8/ff/sample.png",
            "https://files.yande.re/image/sample.jpg",
            "https://nekos.best/api/v2/kick/sample.gif",
            "https://cdn.aibooru.download/original/d1/0b/sample.jpg",
            "https://cdn.waifu.im/sample.jpg",
            "https://i.waifu.pics/sample.gif",
        ],
    )
    @pytest.mark.asyncio
    async def test_legitimate_booru_cdns_allowed_when_ssrf_check_passes(self, _mock_file_env, url):
        req = _make_request(f"/files/{url}")
        with patch("site_tgach.main.is_safe_url", return_value=True) as mock_safe:
            resp = await get_telegram_file(url, req)
        mock_safe.assert_called_once_with(url)
        assert resp.status_code == 301
        assert resp.headers["location"] == url

    @pytest.mark.asyncio
    async def test_single_slash_booru_url_normalized_and_ssrf_checked(self, _mock_file_env):
        raw = "https:/cdn.donmai.us/original/c8/ff/sample.png"
        expected = "https://cdn.donmai.us/original/c8/ff/sample.png"
        req = _make_request(f"/files/{raw}")
        with patch("site_tgach.main.is_safe_url", return_value=True) as mock_safe:
            resp = await get_telegram_file(raw, req)
        mock_safe.assert_called_once_with(expected)
        assert resp.status_code == 301
        assert resp.headers["location"] == expected

    @pytest.mark.asyncio
    async def test_allowed_booru_domain_blocked_when_is_safe_url_returns_false(self, _mock_file_env, caplog):
        url = "https://cdn.donmai.us/original/rebind.png"
        req = _make_request(f"/files/{url}")
        site_main._SSRF_REDIRECT_LOG_TS.clear()
        with (
            caplog.at_level(logging.WARNING, logger=site_main.logger.name),
            patch("site_tgach.main.is_safe_url", return_value=False) as mock_safe,
        ):
            with pytest.raises(HTTPException) as exc1:
                await get_telegram_file(url, req)
            with pytest.raises(HTTPException) as exc2:
                await get_telegram_file(url, req)
        assert mock_safe.call_count == 2
        assert exc1.value.status_code == 403
        assert exc2.value.status_code == 403
        assert sum("SSRF blocked /files redirect" in r.message for r in caplog.records) == 1

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://127.0.0.1/secret.png",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal.jpg",
            "https://cdn.donmai.us:22/port_smuggle.png",
            "https://user:pass@cdn.donmai.us/userinfo.png",
            "https://cdn.donmai.us/crlf\r\nX-Evil: 1",
            "https://evil-gelbooru.com/fake.jpg",
            "https://gelbooru.com.evil.com/fake.jpg",
            "https://admin.gelbooru.com/not_img.jpg",
            "https://evil.example/malware.exe",
        ],
    )
    @pytest.mark.asyncio
    async def test_ssrf_and_domain_bypass_attempts_blocked_403(self, _mock_file_env, bad_url):
        req = _make_request("/files/https://example.invalid/x")
        with pytest.raises(HTTPException) as exc:
            await get_telegram_file(bad_url, req)
        assert exc.value.status_code == 403

    def test_is_allowed_proxy_domain_helper(self):
        assert _is_allowed_proxy_domain("img4.gelbooru.com") is True
        assert _is_allowed_proxy_domain("img.gelbooru.com") is True
        assert _is_allowed_proxy_domain("CDN.DONMAI.US.") is True
        assert _is_allowed_proxy_domain("files.yande.re") is True
        assert _is_allowed_proxy_domain("evil-donmai.us") is False
        assert _is_allowed_proxy_domain("admin.gelbooru.com") is False
        assert _is_allowed_proxy_domain("127.0.0.1") is False


# ==============================================================================
# 2. Dynamic video frame extraction timeouts, caps, negative cache & logging
# ==============================================================================
class TestDynamicVideoThumbExtraction:
    @pytest.mark.asyncio
    async def test_read_capped_response_bytes_stops_at_limit(self):
        big = b"A" * (_VIDEO_THUMB_MAX_DOWNLOAD_BYTES + 200_000)
        resp = _make_stream_ctx(200, big)
        data = await _read_capped_response_bytes(resp, _VIDEO_THUMB_MAX_DOWNLOAD_BYTES)
        assert len(data) == _VIDEO_THUMB_MAX_DOWNLOAD_BYTES

    @pytest.mark.asyncio
    async def test_timeout_uses_client_timeout_logs_debug_and_negative_caches(self, _mock_file_env, caplog):
        fid = "BAAC_timeout_video_wave4"
        req = _make_request(f"/thumb/{fid}")
        mock_session = MagicMock()
        mock_session.get.side_effect = asyncio.TimeoutError()

        with (
            caplog.at_level(logging.DEBUG, logger=site_main.logger.name),
            patch.object(site_main, "PROXY_URL", None),
            patch("site_tgach.main._is_random_dead_file", return_value=False),
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
            patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("videos/v.mp4", "123:tok"))),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.main._proxy_protected_telegram_file", AsyncMock(side_effect=HTTPException(404))),
        ):
            with pytest.raises(HTTPException):
                await get_telegram_file(fid, req)
            assert mock_session.get.call_count == 1
            timeout_arg = mock_session.get.call_args.kwargs["timeout"]
            assert isinstance(timeout_arg, aiohttp.ClientTimeout)
            assert timeout_arg.total == 12.0
            assert fid in _VIDEO_THUMB_FAIL_CACHE

            # Second request skips video download due to negative cache (not dead-file cache)
            with pytest.raises(HTTPException):
                await get_telegram_file(fid, req)
            assert mock_session.get.call_count == 1

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING and "Dynamic video frame" in r.message]
        assert warnings == []
        debugs = [r for r in caplog.records if r.levelno == logging.DEBUG and "TimeoutError" in r.message]
        assert len(debugs) == 1

    @pytest.mark.asyncio
    async def test_timeout_retries_once_with_proxy_url_when_configured(self, _mock_file_env):
        fid = "BAAC_proxy_fallback_wave4"
        req = _make_request(f"/thumb/{fid}")
        fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 150
        mock_session = MagicMock()
        mock_session.get.side_effect = [
            asyncio.TimeoutError(),
            _make_stream_ctx(206, b"V" * 512),
        ]

        with (
            patch.object(site_main, "PROXY_URL", "http://127.0.0.1:8080"),
            patch("site_tgach.main._is_random_dead_file", return_value=False),
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
            patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("videos/vp.mp4", "123:tok"))),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.tagging_worker.extract_video_frame_cpu", return_value=fake_jpeg),
            patch("site_tgach.main.os.path.join", return_value=""),
        ):
            resp = await get_telegram_file(fid, req)

        assert mock_session.get.call_count == 2
        assert mock_session.get.call_args_list[1].kwargs["proxy"] == "http://127.0.0.1:8080"
        assert resp.status_code == 200
        assert resp.media_type == "image/jpeg"

    @pytest.mark.asyncio
    async def test_unrecoverable_video_negative_cached_and_no_warning(self, _mock_file_env, caplog):
        fid = "BAAC_corrupt_video_wave4"
        req = _make_request(f"/thumb/{fid}")
        mock_session = MagicMock()
        mock_session.get.return_value = _make_stream_ctx(206, b"x" * 2048)

        with (
            caplog.at_level(logging.DEBUG, logger=site_main.logger.name),
            patch.object(site_main, "PROXY_URL", None),
            patch("site_tgach.main._is_random_dead_file", return_value=False),
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
            patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("videos/bad.mp4", "123:tok"))),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.tagging_worker.extract_video_frame_cpu", return_value=None) as mock_ext,
            patch("site_tgach.main._proxy_protected_telegram_file", AsyncMock(side_effect=HTTPException(404))),
        ):
            with pytest.raises(HTTPException):
                await get_telegram_file(fid, req)
            assert mock_ext.call_count == 1
            assert fid in _VIDEO_THUMB_FAIL_CACHE

            with pytest.raises(HTTPException):
                await get_telegram_file(fid, req)
            assert mock_ext.call_count == 1

        assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "Dynamic video frame" in r.message]

    @pytest.mark.asyncio
    async def test_404_range_does_not_retry_full_get(self, _mock_file_env):
        fid = "BAAC_404_video_wave4"
        req = _make_request(f"/thumb/{fid}")
        mock_session = MagicMock()
        mock_session.get.return_value = _make_stream_ctx(404, b"")

        with (
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
            patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("videos/gone.mp4", "123:tok"))),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.main._proxy_protected_telegram_file", AsyncMock(side_effect=HTTPException(404))),
        ):
            with pytest.raises(HTTPException):
                await get_telegram_file(fid, req)

        assert mock_session.get.call_count == 1
        assert fid in _VIDEO_THUMB_FAIL_CACHE

    @pytest.mark.asyncio
    async def test_416_range_retries_without_range_and_returns_jpeg(self, _mock_file_env, tmp_path):
        fid = "BAAC_416_video_wave4"
        req = _make_request(f"/thumb/{fid}")
        fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 150
        mock_session = MagicMock()
        mock_session.get.side_effect = [
            _make_stream_ctx(416, b""),
            _make_stream_ctx(200, b"M" * 512),
        ]

        with (
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
            patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("videos/ok.mp4", "123:tok"))),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.tagging_worker.extract_video_frame_cpu", return_value=fake_jpeg),
            patch("site_tgach.main.os.path.join", return_value=str(tmp_path / f"{fid}.jpg")),
        ):
            resp = await get_telegram_file(fid, req)

        assert mock_session.get.call_count == 2
        assert "headers" not in mock_session.get.call_args_list[1].kwargs
        assert resp.status_code == 200
        assert resp.media_type == "image/jpeg"
        assert resp.body == fake_jpeg
        assert fid not in _VIDEO_THUMB_FAIL_CACHE

    @pytest.mark.asyncio
    async def test_tiny_video_skips_ffmpeg_and_negative_caches(self, _mock_file_env):
        fid = "BAAC_tiny_video_wave4"
        req = _make_request(f"/thumb/{fid}")
        mock_session = MagicMock()
        mock_session.get.return_value = _make_stream_ctx(200, b"tiny")

        with (
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
            patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=("videos/tiny.mp4", "123:tok"))),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.tagging_worker.extract_video_frame_cpu") as mock_ext,
            patch("site_tgach.main._proxy_protected_telegram_file", AsyncMock(side_effect=HTTPException(404))),
        ):
            with pytest.raises(HTTPException):
                await get_telegram_file(fid, req)

        mock_ext.assert_not_called()
        assert fid in _VIDEO_THUMB_FAIL_CACHE


# ==============================================================================
# 3. GET /files/<FID> no body_params (fixes FastAPI 400 on body abort)
# ==============================================================================
class TestFilesRouteBodyParamRemoval:
    def test_files_routes_have_no_body_params(self):
        checked = 0
        for route in app.routes:
            if getattr(route, "endpoint", None) is get_telegram_file:
                assert route.dependant.body_params == [], f"{route.path} still has body_params!"
                checked += 1
        assert checked >= 7

    def test_get_files_ignores_json_content_type_body(self, _mock_file_env):
        client = TestClient(app, raise_server_exceptions=False)
        with (
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch("site_tgach.main.get_file_mirrors", AsyncMock(return_value={})),
            patch("site_tgach.main.get_cached_file_path", AsyncMock(return_value=None)),
        ):
            resp = client.request(
                "GET",
                "/files/BAACAgIAAyEGAASvQFzKAAEBRtJqunQ7wqSbwPGkEsZ6PQmzQiyMqwAC-qoAAu2M0En5TCnXo2qmFD0E/test.mp4",
                headers={"content-type": "application/json"},
                content=b"{malformed-json",
            )
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_serve_telegram_file_prevents_recursion(self, _mock_file_env):
        req = _make_request("/files/BAAC_loop")
        with pytest.raises(HTTPException) as exc:
            await _serve_telegram_file("BAAC_loop", req, visited_fids={"BAAC_loop"})
        assert exc.value.status_code == 404
        assert "recursion" in exc.value.detail.lower()


# ==============================================================================
# 4. socket.send() log filter & disconnect handling in telegram stream proxy
# ==============================================================================
class TestDisconnectAndSocketSendNoise:
    def test_no_parsing_filter_suppresses_socket_send_only(self):
        flt = NoParsingFilter()
        noisy = logging.LogRecord(
            name="asyncio",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="socket.send() raised exception.",
            args=(),
            exc_info=None,
        )
        normal = logging.LogRecord(
            name="asyncio",
            level=logging.WARNING,
            pathname=__file__,
            lineno=2,
            msg="Task was destroyed but it is pending!",
            args=(),
            exc_info=None,
        )
        assert flt.filter(noisy) is False
        assert flt.filter(normal) is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc_to_raise",
        [
            BrokenPipeError("broken pipe"),
            ConnectionAbortedError("aborted"),
            ConnectionResetError("reset by peer"),
        ],
    )
    async def test_proxy_protected_telegram_file_handles_client_disconnect(self, caplog, exc_to_raise):
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {"Content-Type": "video/mp4"}
        mock_resp.release = MagicMock()

        async def _broken_iter(_sz):
            yield b"chunk1"
            raise exc_to_raise

        mock_resp.content = MagicMock()
        mock_resp.content.iter_chunked = _broken_iter
        mock_session = AsyncMock()
        mock_session.get.return_value = mock_resp

        with (
            caplog.at_level(logging.DEBUG, logger=site_main.logger.name),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.main.is_catbox_available", return_value=False),
        ):
            res = await _proxy_protected_telegram_file("BAAC_disc", "videos/v.mp4", "123:tok")
            chunks = [c async for c in res.body_iterator]

        assert chunks == [b"chunk1"]
        assert mock_resp.release.called
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING and "STREAM_PROXY" in r.message]

    @pytest.mark.asyncio
    async def test_proxy_protected_telegram_file_handles_local_protocol_error(self, caplog):
        class LocalProtocolError(Exception):
            pass

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {"Content-Type": "video/mp4"}
        mock_resp.release = MagicMock()

        async def _proto_iter(_sz):
            yield b"start"
            raise LocalProtocolError("Too little data")

        mock_resp.content = MagicMock()
        mock_resp.content.iter_chunked = _proto_iter
        mock_session = AsyncMock()
        mock_session.get.return_value = mock_resp

        with (
            caplog.at_level(logging.DEBUG, logger=site_main.logger.name),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
            patch("site_tgach.main.is_catbox_available", return_value=False),
        ):
            res = await _proxy_protected_telegram_file("BAAC_proto", "videos/v.mp4", "123:tok")
            chunks = [c async for c in res.body_iterator]

        assert chunks == [b"start"]
        assert mock_resp.release.called
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR and "STREAM_PROXY" in r.message]
