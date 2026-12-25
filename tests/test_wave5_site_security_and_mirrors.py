import gzip
import hashlib
import io
import pathlib
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers, UploadFile
from starlette.requests import Request
from starlette.responses import Response

sys.modules["bjoern"] = MagicMock()

import site_tgach.image_processing as img_proc
import site_tgach.main as site_main
import site_tgach.security as sec
import site_tgach.voice_processing as voice_proc


ROOT = pathlib.Path(__file__).resolve().parent.parent


def _make_request(path: str, method: str = "GET", headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "scheme": "https",
        "headers": headers or [(b"host", b"tgach.top")],
        "query_string": b"",
        "client": ("203.0.113.10", 12345),
    }
    return Request(scope)


class _FakeAiohttpResp:
    def __init__(self, status: int, headers: dict | None = None, json_data: dict | None = None, chunks: list[bytes] | None = None):
        self.status = status
        self.headers = headers or {}
        self._json_data = json_data or {}
        self._chunks = chunks or [b"data"]
        self.released = False

        class _Content:
            def __init__(self, items):
                self._items = items

            async def iter_chunked(self, _size):
                for item in self._items:
                    yield item

        self.content = _Content(self._chunks)

    async def json(self):
        return self._json_data

    def release(self):
        self.released = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class _FakeAiohttpSession:
    def __init__(self, responses):
        self.closed = False
        self._responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _AsyncCallableSession:
    def __init__(self, responses):
        self.closed = False
        self._responses = list(responses)
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.asyncio
async def test_fetch_telegram_path_transient_errors_do_not_mark_dead():
    for scenario in (
        [_FakeAiohttpResp(429, json_data={"ok": False, "description": "Too Many Requests: retry after 5"})],
        [TimeoutError("timeout")],
        [_FakeAiohttpResp(503, json_data={"ok": False, "description": "Service Unavailable"})],
    ):
        fake_session = _FakeAiohttpSession(scenario)
        with (
            patch.object(site_main, "GLOBAL_HTTP_SESSION", fake_session),
            patch.object(site_main, "PROXY_URL", ""),
            patch.object(site_main, "_mark_random_dead_file") as mock_mark,
        ):
            path_val, is_perm = await site_main._fetch_telegram_path_result("AgAC_transient", "123:tok")
            assert path_val is None
            assert is_perm is False
            mock_mark.assert_not_called()

    # Direct wrapper also returns None without marking dead
    fake_session = _FakeAiohttpSession([_FakeAiohttpResp(429)])
    with (
        patch.object(site_main, "GLOBAL_HTTP_SESSION", fake_session),
        patch.object(site_main, "PROXY_URL", ""),
        patch.object(site_main, "_mark_random_dead_file") as mock_mark,
    ):
        assert await site_main._fetch_telegram_path("AgAC_transient", "123:tok") is None
        mock_mark.assert_not_called()


@pytest.mark.asyncio
async def test_get_cached_file_path_transient_vs_permanent_dead_marking():
    fid_transient = "AgAC_wave5_transient_1"
    fid_permanent = "AgAC_wave5_permanent_1"
    site_main.RANDOM_DEAD_FILE_IDS.pop(fid_transient, None)
    site_main.RANDOM_DEAD_FILE_IDS.pop(fid_permanent, None)

    fake_bot = MagicMock(id=111, token="111:AAA")
    fake_pool = MagicMock()
    fake_pool.get_main_bot.return_value = fake_bot
    fake_pool.get_bot_by_id.return_value = fake_bot
    fake_pool.all_bots = [fake_bot]
    fake_pool.init_stream = MagicMock()

    with (
        patch.object(site_main, "global_bot_pool", fake_pool),
        patch.object(site_main, "_get_cache_backend_safe", return_value=None),
        patch.object(site_main, "get_file_owner_id", AsyncMock(return_value=111)),
        patch.object(site_main, "_fetch_telegram_path_result", AsyncMock(return_value=(None, False))),
        patch.object(site_main, "_mark_random_dead_file") as mock_mark,
    ):
        assert await site_main.get_cached_file_path(fid_transient, allow_protected_tokens=True) is None
        mock_mark.assert_not_called()

    with (
        patch.object(site_main, "global_bot_pool", fake_pool),
        patch.object(site_main, "_get_cache_backend_safe", return_value=None),
        patch.object(site_main, "get_file_owner_id", AsyncMock(return_value=111)),
        patch.object(site_main, "_fetch_telegram_path_result", AsyncMock(return_value=(None, True))),
        patch.object(site_main, "_mark_random_dead_file") as mock_mark,
    ):
        assert await site_main.get_cached_file_path(fid_permanent, allow_protected_tokens=True) is None
        mock_mark.assert_called_once_with(fid_permanent)


@pytest.mark.asyncio
async def test_serve_telegram_file_serves_mirrors_even_when_dead_cached():
    fid = "AgAC_wave5_mirrored_dead"
    site_main.RANDOM_DEAD_FILE_IDS[fid] = 10**12
    try:
        req = _make_request(f"/files/{fid}")
        with (
            patch("common.database.is_file_permanently_failed", AsyncMock(return_value=False)),
            patch.object(site_main, "is_request_from_ru", AsyncMock(return_value=False)),
            patch.object(site_main, "_get_cache_backend_safe", return_value=None),
            patch.object(site_main, "get_file_mirrors", AsyncMock(return_value={"r2": "https://cdn.example/file.jpg"})),
            patch.object(site_main, "get_cached_file_path", AsyncMock(return_value=None)) as mock_tg,
        ):
            resp = await site_main._serve_telegram_file(fid, req)
            assert resp.status_code == 307
            assert resp.headers["location"] == "https://cdn.example/file.jpg"
            mock_tg.assert_not_called()
    finally:
        site_main.RANDOM_DEAD_FILE_IDS.pop(fid, None)


@pytest.mark.asyncio
async def test_check_url_alive_uses_verify_true_and_blocks_ssrf_redirects():
    site_main.URL_STATUS_CACHE.clear()
    captured_kwargs = {}

    for target in ("http://127.0.0.1/secret", "http://169.254.169.254/latest/meta-data/"):
        class _FakeClient:
            def __init__(self, **kwargs):
                captured_kwargs.update(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def head(self, _url):
                return MagicMock(status_code=302, headers={"Location": target})

        url = f"https://cdn.example.com/{hashlib.md5(target.encode()).hexdigest()}.jpg"
        with (
            patch.object(site_main.httpx, "AsyncClient", _FakeClient),
            patch.object(site_main, "is_safe_url", side_effect=lambda u: "cdn.example.com" in u),
        ):
            alive = await site_main.check_url_alive(url)
            assert alive is False
            assert captured_kwargs["verify"] is True
            assert captured_kwargs["follow_redirects"] is False


@pytest.mark.asyncio
async def test_proxy_range_416_retry_and_200_content_length_and_redirect_ssrf():
    # _build_proxy_media_headers_and_disposition copies Content-Length on 200
    resp_200 = _FakeAiohttpResp(200, headers={"Content-Type": "video/mp4", "Content-Length": "12345"})
    hdrs = site_main._build_proxy_media_headers_and_disposition(
        resp=resp_200,
        fallback_path="videos/test.mp4",
        filename="test.mp4",
        media_type="video/mp4",
        cache_control="public, max-age=60",
    )
    assert hdrs["Content-Length"] == "12345"

    # _proxy_protected_telegram_file retries without Range on 416
    tg_session = _AsyncCallableSession([
        _FakeAiohttpResp(416, headers={"Content-Range": "bytes */10"}),
        _FakeAiohttpResp(200, headers={"Content-Type": "video/mp4", "Content-Length": "10"}, chunks=[b"0123456789"]),
    ])
    req_range = _make_request("/files/BAAC_r", headers=[(b"host", b"tgach.top"), (b"range", b"bytes=999-")])
    with (
        patch.object(site_main, "_get_shared_aiohttp_session", return_value=tg_session),
        patch.object(site_main, "is_catbox_available", return_value=False),
        patch.object(site_main, "PROXY_URL", ""),
    ):
        streaming = await site_main._proxy_protected_telegram_file("BAAC_r", "videos/r.mp4", "tok", "r.mp4", req_range)
        assert streaming.status_code == 200
        assert streaming.headers["Content-Length"] == "10"
        assert "Range" in tg_session.calls[0][1]["headers"]
        assert "Range" not in tg_session.calls[1][1]["headers"]

    # _proxy_external_url retries without Range on 416 and blocks unsafe redirect
    ext_session = _AsyncCallableSession([
        _FakeAiohttpResp(416),
        _FakeAiohttpResp(200, headers={"Content-Type": "video/mp4", "Content-Length": "4"}, chunks=[b"abcd"]),
    ])
    with (
        patch.object(site_main, "_get_shared_aiohttp_session", return_value=ext_session),
        patch.object(site_main, "is_safe_url", return_value=True),
    ):
        ext_resp = await site_main._proxy_external_url("https://i.ibb.co/v.mp4", "v.mp4", req_range)
        assert ext_resp.status_code == 200
        assert ext_resp.headers["Content-Length"] == "4"
        assert len(ext_session.calls) == 2

    # 302 to 127.0.0.1 is blocked
    redir_session = _AsyncCallableSession([
        _FakeAiohttpResp(302, headers={"Location": "http://127.0.0.1/internal"}),
    ])
    with (
        patch.object(site_main, "_get_shared_aiohttp_session", return_value=redir_session),
        patch.object(site_main, "is_safe_url", side_effect=lambda u: "i.ibb.co" in u),
    ):
        with pytest.raises(HTTPException) as exc:
            await site_main._proxy_external_url("https://i.ibb.co/r.jpg", "r.jpg")
        assert exc.value.status_code == 404

    # 429 -> 503, 500 -> 502
    for upstream_code, expected_code in ((429, 503), (500, 502)):
        err_session = _AsyncCallableSession([_FakeAiohttpResp(upstream_code)])
        with (
            patch.object(site_main, "_get_shared_aiohttp_session", return_value=err_session),
            patch.object(site_main, "is_safe_url", return_value=True),
        ):
            with pytest.raises(HTTPException) as exc:
                await site_main._proxy_external_url("https://i.ibb.co/err.jpg", "err.jpg")
            assert exc.value.status_code == expected_code


@pytest.mark.asyncio
async def test_static_exception_returns_500_not_200():
    req = _make_request("/static/js/main.min.js")

    async def boom(_request):
        raise RuntimeError("disk boom")

    resp = await site_main.language_middleware(req, boom)
    assert resp.status_code == 500


def test_safe_a_replacer_preserves_single_amp_entity():
    escaped_input = "&lt;a href=&quot;https://example.com/?a=1&amp;b=2&quot;&gt;link&lt;/a&gt;"
    rendered = site_main._apply_bbcode_and_effects(escaped_input)
    assert 'href="https://example.com/?a=1&amp;b=2"' in rendered
    assert "&amp;amp;" not in rendered

    bad_scheme = "&lt;a href=&quot;javascript:alert(1)&quot;&gt;bad&lt;/a&gt;"
    assert "javascript:" not in site_main._apply_bbcode_and_effects(bad_scheme)


@pytest.mark.asyncio
async def test_voice_processing_rejects_php_and_invalid_magic():
    bad_ext_file = UploadFile(
        file=io.BytesIO(b"OggS\x00\x02\x00\x00"),
        filename="../../shell.php",
        headers=Headers({"content-type": "audio/ogg"}),
    )
    with pytest.raises(HTTPException) as exc:
        await voice_proc.process_and_upload_voice(bad_ext_file, 1024 * 1024, AsyncMock(), 123)
    assert exc.value.status_code == 400

    bad_magic_file = UploadFile(
        file=io.BytesIO(b"<?php echo 1; ?>"),
        filename="voice.ogg",
        headers=Headers({"content-type": "audio/ogg"}),
    )
    with pytest.raises(HTTPException) as exc:
        await voice_proc.process_and_upload_voice(bad_magic_file, 1024 * 1024, AsyncMock(), 123)
    assert exc.value.status_code == 400

    assert img_proc.is_valid_media_magic(b"fLaC\x00\x00\x00\x22", ".flac") is True


@pytest.mark.asyncio
async def test_image_processing_upload_mirrors_no_unbound_local_error():
    mock_bot = MagicMock()
    mock_bot.token = "123:tok"
    mock_bot.get_file = AsyncMock(return_value=MagicMock(file_path=None))

    with (
        patch.object(img_proc, "SHADOW_CHANNEL_ID", None),
        patch.object(img_proc, "has_available_hf_repo", return_value=False),
        patch.object(img_proc, "is_0x0_available", return_value=True),
        patch.object(img_proc, "upload_url_to_0x0", AsyncMock()) as mock_0x0,
        patch("common.database.add_to_mirror_queue", AsyncMock()) as mock_queue,
    ):
        await img_proc._upload_mirrors_task(mock_bot, "AgAC_empty_path", file_bytes=b"1234", filename="a.jpg")
        mock_0x0.assert_not_awaited()
        queued = [c.args for c in mock_queue.await_args_list]
        assert ("AgAC_empty_path", "catbox") in queued
        assert ("AgAC_empty_path", "0x0") in queued


def test_templates_and_static_bundles_security_and_sync():
    admin_html = (ROOT / "site_tgach/templates/admin.jinja2").read_text(encoding="utf-8")
    admin_js = (ROOT / "site_tgach/static/js/admin.js").read_text(encoding="utf-8")
    useful_html = (ROOT / "site_tgach/templates/useful.jinja2").read_text(encoding="utf-8")
    game_abu_html = (ROOT / "site_tgach/templates/game_abu.jinja2").read_text(encoding="utf-8")
    thread_html = (ROOT / "site_tgach/templates/thread.jinja2").read_text(encoding="utf-8")

    assert 'admin.js?v={{ static_version }}' in admin_html
    assert 'game_abu.js?v={{ static_version }}' in game_abu_html
    assert '<div class="log-entry">${l}</div>' not in admin_html
    assert "onclick=\"unbanHash('${item.hash_value}')\"" not in admin_html
    assert 'href="${item.url}"' not in admin_html
    assert "onclick=\"AdminAction." not in admin_html
    assert "onclick=\"AdminManager.clearFirewall('${t.ip}')\"" not in admin_js
    assert 'href="/docs"' not in useful_html
    assert 'replace(\'\\"\', \'\\\\\\"\')' not in thread_html

    js_src = (ROOT / "site_tgach/static/js/main.src.js").read_bytes()
    assert (ROOT / "site_tgach/static/js/main.js").read_bytes() == js_src
    assert gzip.decompress((ROOT / "site_tgach/static/js/main.js.gz").read_bytes()) == js_src
    js_min = (ROOT / "site_tgach/static/js/main.min.js").read_bytes()
    assert len(js_min) < len(js_src)
    assert gzip.decompress((ROOT / "site_tgach/static/js/main.min.js.gz").read_bytes()) == js_min

    css_src = (ROOT / "site_tgach/static/css/style.src.css").read_bytes()
    assert b"2147483648" not in css_src
    assert (ROOT / "site_tgach/static/css/style.css").read_bytes() == css_src
    assert gzip.decompress((ROOT / "site_tgach/static/css/style.css.gz").read_bytes()) == css_src
    css_min = (ROOT / "site_tgach/static/css/style.min.css").read_bytes()
    assert len(css_min) < len(css_src)
    assert b"2147483648" not in css_min
    assert gzip.decompress((ROOT / "site_tgach/static/css/style.min.css.gz").read_bytes()) == css_min

    assert site_main.templates.env.globals["static_version"] == "10.10"


@pytest.mark.asyncio
async def test_country_cookie_httponly_false_and_security_unicode_digits():
    req = _make_request("/b/threads/")

    async def call_next(_req):
        return Response("ok")

    with (
        patch.object(site_main, "get_real_ip", return_value="8.8.8.8"),
        patch.object(site_main, "get_country_by_ip", AsyncMock(return_value="RU")),
    ):
        resp = await site_main.country_cookie_middleware(req, call_next)
    set_cookie = resp.headers.get("set-cookie", "")
    assert "user_country=RU" in set_cookie
    assert "HttpOnly" not in set_cookie
    assert "SameSite=lax" in set_cookie

    # Non-ASCII superscript digit does not crash is_safe_url
    assert sec.is_safe_url("http://²/") is False

    # Same-origin API fetch without Referer is NOT flagged as bot
    api_req = _make_request(
        "/api/roulette",
        headers=[
            (b"host", b"tgach.top"),
            (b"user-agent", b"Mozilla/5.0"),
            (b"accept-language", b"ru-RU,ru;q=0.9"),
            (b"sec-fetch-site", b"same-origin"),
        ],
    )
    assert site_main.is_bot_by_headers(api_req) is False

    scraper_req = _make_request(
        "/api/roulette",
        headers=[
            (b"host", b"tgach.top"),
            (b"user-agent", b"python-requests/2.31"),
        ],
    )
    assert site_main.is_bot_by_headers(scraper_req) is True

    # loli / lolicon / lolis removed from site ANIME_COMMAND_MAP
    for forbidden_key in ("loli", "lolicon", "lolis", "Loli", "Lolicon", "Lolis", "LOLI", "LOLICON", "LOLIS"):
        assert forbidden_key not in site_main.ANIME_COMMAND_MAP
