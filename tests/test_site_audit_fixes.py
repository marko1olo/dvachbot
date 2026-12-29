import gzip
import hashlib
import logging
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.testclient import TestClient

import site_tgach.catbox as catbox
import site_tgach.main as site_main


REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_request(
    path: str = "/health",
    method: str = "GET",
    client_host: str = "127.0.0.1",
    headers: dict[str, str] | None = None,
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": b"",
        "headers": raw_headers,
        "client": (client_host, 50000),
        "server": ("127.0.0.1", 8000),
    }
    return Request(scope)


class TestCatboxStreamingAndSuppression:
    @pytest.fixture(autouse=True)
    def _reset_catbox_state(self):
        orig_hash = catbox.CATBOX_HASH
        orig_hash_until = catbox._CATBOX_HASH_DISABLED_UNTIL
        orig_hash_disabled = catbox._CATBOX_HASH_DISABLED
        orig_global_until = catbox._CATBOX_GLOBAL_DISABLED_UNTIL
        orig_last_log_until = catbox._CATBOX_LAST_PAUSE_LOG_UNTIL
        catbox._CATBOX_HASH_DISABLED_UNTIL = 0.0
        catbox._CATBOX_HASH_DISABLED = False
        catbox._CATBOX_GLOBAL_DISABLED_UNTIL = 0.0
        catbox._CATBOX_LAST_PAUSE_LOG_UNTIL = 0.0
        yield
        catbox.CATBOX_HASH = orig_hash
        catbox._CATBOX_HASH_DISABLED_UNTIL = orig_hash_until
        catbox._CATBOX_HASH_DISABLED = orig_hash_disabled
        catbox._CATBOX_GLOBAL_DISABLED_UNTIL = orig_global_until
        catbox._CATBOX_LAST_PAUSE_LOG_UNTIL = orig_last_log_until

    @pytest.mark.asyncio
    async def test_upload_file_streams_handle_without_read_bytes_and_closes(self, tmp_path):
        sample = tmp_path / "sample.bin"
        payload = b"x" * 2048
        sample.write_bytes(payload)

        captured_handles = []

        async def mock_send(client, url, data, files=None):
            assert files is not None
            fname, handle = files["fileToUpload"]
            assert fname == "sample.bin"
            assert not isinstance(handle, (bytes, bytearray))
            assert hasattr(handle, "read")
            captured_handles.append(handle)
            assert handle.closed is False
            assert handle.read() == payload
            return httpx.Response(200, text="https://files.catbox.moe/streamok.bin")

        with (
            patch.object(Path, "read_bytes", side_effect=AssertionError("read_bytes must not be called")),
            patch.object(catbox, "_send_request", side_effect=mock_send),
        ):
            result = await catbox.upload_file_to_catbox(str(sample))

        assert result == "https://files.catbox.moe/streamok.bin"
        assert len(captured_handles) == 1
        assert captured_handles[0].closed is True

    @pytest.mark.asyncio
    async def test_invalid_uploader_rewinds_file_and_suppresses_bad_hash_forever(self, tmp_path, caplog):
        sample = tmp_path / "img.png"
        sample.write_bytes(b"PNGDATA123")
        catbox.CATBOX_HASH = "bad_hash_xyz"

        calls = []

        async def mock_send(client, url, data, files=None):
            calls.append(dict(data))
            _, handle = files["fileToUpload"]
            body = handle.read()
            assert body == b"PNGDATA123"
            if "userhash" in data:
                return httpx.Response(412, text="invalid uploader")
            return httpx.Response(200, text="https://files.catbox.moe/anon.png")

        with caplog.at_level("WARNING", logger="catbox"), patch.object(catbox, "_send_request", side_effect=mock_send):
            first = await catbox.upload_file_to_catbox(str(sample))
            second = await catbox.upload_file_to_catbox(str(sample))

        assert first == "https://files.catbox.moe/anon.png"
        assert second == "https://files.catbox.moe/anon.png"
        assert len(calls) == 3
        assert "userhash" in calls[0]
        assert "userhash" not in calls[1]
        assert "userhash" not in calls[2]
        assert catbox.CATBOX_HASH is None
        assert catbox._CATBOX_HASH_DISABLED is True
        assert catbox.is_catbox_available() is True
        assert sum("zeroed CATBOX_HASH" in rec.message for rec in caplog.records) == 1

    @pytest.mark.asyncio
    async def test_anonymous_invalid_uploader_pauses_globally_without_hammering(self):
        catbox.CATBOX_HASH = None
        resp = httpx.Response(412, text="invalid uploader")

        with patch.object(catbox, "_send_request", new_callable=AsyncMock, return_value=resp) as mock_send:
            res1 = await catbox.upload_bytes_to_catbox(b"abc", "a.jpg")
            res2 = await catbox.upload_bytes_to_catbox(b"abc", "b.jpg")

        assert res1 is None
        assert res2 is None
        assert mock_send.await_count == 1
        assert catbox.is_catbox_available() is False

    @pytest.mark.asyncio
    async def test_all_strategies_network_error_pauses_globally_once(self, caplog):
        catbox.CATBOX_HASH = None
        orig_proxy = catbox.PROXY_URL
        catbox.PROXY_URL = "http://127.0.0.1:9999"
        try:
            with (
                caplog.at_level("WARNING", logger="catbox"),
                patch.object(
                    catbox,
                    "_send_request",
                    new_callable=AsyncMock,
                    side_effect=httpx.ConnectTimeout("timed out"),
                ) as mock_send,
                patch("asyncio.sleep", new_callable=AsyncMock),
            ):
                r1 = await catbox.upload_bytes_to_catbox(b"abc", "a.jpg")
                r2 = await catbox.upload_bytes_to_catbox(b"def", "b.jpg")
            assert r1 is None
            assert r2 is None
            assert mock_send.await_count == 2
            assert catbox.is_catbox_available() is False
            assert sum("Pausing Catbox uploads" in rec.message for rec in caplog.records) == 1
        finally:
            catbox.PROXY_URL = orig_proxy


class TestProxyExternalUrlCatboxCircuitBreaker:
    @pytest.fixture(autouse=True)
    def _reset_cb(self):
        site_main._CATBOX_CB_STATE["failures"] = 0
        site_main._CATBOX_CB_STATE["open_until"] = 0.0
        yield
        site_main._CATBOX_CB_STATE["failures"] = 0
        site_main._CATBOX_CB_STATE["open_until"] = 0.0

    @pytest.mark.asyncio
    async def test_catbox_circuit_breaker_trips_and_uses_finite_timeouts(self, caplog):
        mock_session = AsyncMock()
        mock_session.get.side_effect = aiohttp.ClientConnectionError("refused")

        with (
            caplog.at_level(logging.WARNING, logger=site_main.logger.name),
            patch("site_tgach.main.is_safe_url", return_value=True),
            patch("site_tgach.main._get_shared_aiohttp_session", return_value=mock_session),
        ):
            for _ in range(3):
                with pytest.raises(HTTPException) as exc:
                    await site_main._proxy_external_url("https://files.catbox.moe/down.jpg")
                assert exc.value.status_code == 404

            # Verify finite timeouts passed to aiohttp
            timeout = mock_session.get.call_args.kwargs["timeout"]
            assert timeout.connect == 6.0
            assert timeout.sock_connect == 6.0
            assert timeout.sock_read == 15.0
            assert timeout.total == 25.0

            # Exponential backoff keeps breaker open and logs only on closed -> open transition
            site_main._record_catbox_proxy_failure()
            assert site_main._is_catbox_circuit_open() is True
            assert sum("circuit-breaker OPEN" in r.message for r in caplog.records) == 1

            # 4th call fast-fails with 503 without touching session.get
            with pytest.raises(HTTPException) as exc:
                await site_main._proxy_external_url("https://files.catbox.moe/down2.jpg")
            assert exc.value.status_code == 503
            assert mock_session.get.await_count == 3

            # Non-Catbox URL still goes through while Catbox breaker is open
            mock_ok = AsyncMock()
            mock_ok.status = 200
            mock_ok.headers = {"Content-Type": "image/jpeg"}
            mock_ok.release = MagicMock()
            mock_session.get.side_effect = None
            mock_session.get.return_value = mock_ok

            resp = await site_main._proxy_external_url(
                "https://i.ibb.co/ok.jpg",
                request=_make_request("/files/ok", method="HEAD"),
            )
            assert resp.status_code == 200
            assert mock_session.get.await_count == 4


class TestHealthTelemetryPrivacyAndMiddleware:
    def test_health_public_vs_direct_loopback_via_testclient(self, isolated_test_db):
        client_loopback = TestClient(site_main.app, client=("127.0.0.1", 50000))

        # Direct loopback gets full telemetry
        res_local = client_loopback.get("/health")
        assert res_local.status_code == 200
        body_local = res_local.json()
        assert body_local["status"] == "ok"
        assert body_local["db_ok"] is True
        assert "pid" in body_local
        assert "rss_mb" in body_local["process"]
        assert "vms_mb" in body_local["process"]
        assert "threads" in body_local["process"]
        assert "ip_bans" in body_local["runtime"]
        assert "known_ips" in body_local["runtime"]
        assert "active_connections" in body_local["runtime"]

        # Any proxy forwarding header hides internal telemetry
        for hdr_name in ("X-Forwarded-For", "CF-Connecting-IP", "X-Real-IP"):
            res_pub = client_loopback.get("/healthz", headers={hdr_name: "203.0.113.10"})
            assert res_pub.status_code == 200
            assert res_pub.json() == {"status": "ok", "db_ok": True}

    @pytest.mark.asyncio
    async def test_health_zero_arg_is_minimal_fail_closed(self, isolated_test_db):
        resp = await site_main.site_healthz()
        assert resp.status_code == 200
        assert resp.body == b'{"status":"ok","db_ok":true}'

    @pytest.mark.asyncio
    async def test_visitor_do_log_includes_http_status_code(self):
        site_main.KNOWN_IPS.add("198.51.100.42")
        req = _make_request("/b/threads/", client_host="198.51.100.42")

        async def call_next(_req):
            return Response(status_code=206)

        with (
            patch.object(site_main, "get_real_ip", return_value="198.51.100.42"),
            patch.object(site_main.v_logger, "info") as mock_info,
        ):
            resp = await site_main.custom_access_log_middleware(req, call_next)

        assert resp.status_code == 206
        logged = [c.args[0] for c in mock_info.call_args_list]
        assert any("[DO] 198.51.100.42 | Browsing /b/ -> 206" in msg for msg in logged)

    @pytest.mark.asyncio
    async def test_user_country_cookie_remains_httponly_false_samesite_lax(self):
        req = _make_request("/", client_host="198.51.100.99")

        async def call_next(_req):
            return Response(content="ok", status_code=200)

        with (
            patch.object(site_main, "get_real_ip", return_value="198.51.100.99"),
            patch.object(site_main, "get_country_by_ip", new_callable=AsyncMock, return_value="RU"),
        ):
            resp = await site_main.country_cookie_middleware(req, call_next)

        set_cookie = resp.headers.get("set-cookie", "")
        assert "user_country=RU" in set_cookie
        assert "samesite=lax" in set_cookie.lower()
        assert "httponly" not in set_cookie.lower()


class TestSiteGcThrottle:
    def test_gc_throttle_respects_rss_interval_and_growth(self):
        orig_ts = site_main._LAST_SITE_GC_TS
        orig_rss = site_main._LAST_SITE_GC_RSS_MB
        try:
            site_main._LAST_SITE_GC_TS = 0.0
            site_main._LAST_SITE_GC_RSS_MB = 0.0

            with (
                patch.object(site_main, "get_site_process_snapshot", return_value={"rss_mb": 600.0}),
                patch("gc.collect") as mock_gc,
                patch.object(site_main.time, "monotonic", return_value=1000.0),
            ):
                assert site_main._maybe_run_site_gc() is False
                assert mock_gc.call_count == 0

            with (
                patch.object(site_main, "get_site_process_snapshot", return_value={"rss_mb": 1300.0}),
                patch("gc.collect") as mock_gc,
                patch.object(site_main.time, "monotonic", return_value=2000.0),
            ):
                assert site_main._maybe_run_site_gc() is True
                assert mock_gc.call_count == 1

            # Blocked by 1800s cooldown
            with (
                patch.object(site_main, "get_site_process_snapshot", return_value={"rss_mb": 1600.0}),
                patch("gc.collect") as mock_gc,
                patch.object(site_main.time, "monotonic", return_value=2500.0),
            ):
                assert site_main._maybe_run_site_gc() is False
                assert mock_gc.call_count == 0

            # After cooldown, blocked when growth < 150 MB
            with (
                patch.object(site_main, "get_site_process_snapshot", return_value={"rss_mb": 1380.0}),
                patch("gc.collect") as mock_gc,
                patch.object(site_main.time, "monotonic", return_value=4000.0),
            ):
                assert site_main._maybe_run_site_gc() is False
                assert mock_gc.call_count == 0

            # After cooldown with growth >= 150 MB, runs GC
            with (
                patch.object(site_main, "get_site_process_snapshot", return_value={"rss_mb": 1500.0}),
                patch("gc.collect") as mock_gc,
                patch.object(site_main.time, "monotonic", return_value=4001.0),
            ):
                assert site_main._maybe_run_site_gc() is True
                assert mock_gc.call_count == 1
        finally:
            site_main._LAST_SITE_GC_TS = orig_ts
            site_main._LAST_SITE_GC_RSS_MB = orig_rss


class TestFrontendBundlesCssTunnelAndIsolation:
    def test_js_view_mode_link_rewriter_with_node(self):
        node = shutil.which("node")
        assert node is not None, "node is required to test resolveBoardViewModeHref"

        src = (REPO_ROOT / "site_tgach" / "static" / "js" / "main.src.js").read_text(encoding="utf-8")
        match = re.search(
            r"(const TGACH_KNOWN_BOARD_IDS = new Set\(.*?\nfunction resolveBoardViewModeHref\(.*?\n\})",
            src,
            re.DOTALL,
        )
        assert match is not None, "resolveBoardViewModeHref block not found in main.src.js"
        snippet = match.group(1)

        script = (
            snippet
            + """
const assert = require('assert');
const mustNotRewrite = [
    '/about/', '/faq/', '/useful/', '/tags/', '/rules/', '/welcome/',
    '/overboard/', '/api/', '/archive/', '/archive/threads/',
    '/login/', '/my/', '/favourites/', '/history/', '/newspaper/',
    '/roulette/', '/tv/random', '/admin/', '/health/'
];
for (const href of mustNotRewrite) {
    assert.strictEqual(resolveBoardViewModeHref(href, 'catalog', false), null, 'should not rewrite ' + href);
    assert.strictEqual(resolveBoardViewModeHref(href, 'catalog', true), null, 'should not rewrite container ' + href);
}
assert.strictEqual(resolveBoardViewModeHref('/b/', 'catalog', false), '/b/catalog/');
assert.strictEqual(resolveBoardViewModeHref('/b/threads/', 'catalog', true), '/b/catalog/');
assert.strictEqual(resolveBoardViewModeHref('/tv/', 'catalog', false), '/tv/catalog/');
assert.strictEqual(resolveBoardViewModeHref('/wh40k/', 'chat', false), '/wh40k/chat/');
assert.strictEqual(resolveBoardViewModeHref('/newboard/threads/', 'catalog', true), '/newboard/catalog/');
assert.strictEqual(resolveBoardViewModeHref('/randompage/', 'catalog', false), null);
assert.strictEqual(resolveBoardViewModeHref('/b/threads/', 'threads', true), null);
assert.strictEqual(resolveBoardViewModeHref('/b/catalog/', 'catalog', true), null);
console.log('NODE_LINK_REWRITER_OK');
"""
        )
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
        assert "NODE_LINK_REWRITER_OK" in res.stdout

    def test_scroll_manager_does_not_leave_loading_text_on_thread_pages(self):
        src = (REPO_ROOT / "site_tgach" / "static" / "js" / "main.src.js").read_text(encoding="utf-8")
        assert "if (this.isThread && !isSkeleton)" in src
        assert "if (!boardId) {\n            this.loading = false;\n            if (this.loader) this.loader.style.display = 'none';" in src.replace("\r\n", "\n")

    def test_static_js_css_and_gz_sha256_parity(self):
        groups = [
            (
                REPO_ROOT / "site_tgach/static/js/main.src.js",
                [
                    REPO_ROOT / "site_tgach/static/js/main.js",
                    REPO_ROOT / "site_tgach/static/js/main.min.js",
                ],
                [
                    REPO_ROOT / "site_tgach/static/js/main.js.gz",
                    REPO_ROOT / "site_tgach/static/js/main.min.js.gz",
                ],
            ),
            (
                REPO_ROOT / "site_tgach/static/css/style.src.css",
                [
                    REPO_ROOT / "site_tgach/static/css/style.css",
                    REPO_ROOT / "site_tgach/static/css/style.min.css",
                ],
                [
                    REPO_ROOT / "site_tgach/static/css/style.css.gz",
                    REPO_ROOT / "site_tgach/static/css/style.min.css.gz",
                ],
            ),
        ]
        for src_path, raw_copies, gz_copies in groups:
            raw = src_path.read_bytes()
            assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {src_path}"
            src_sha = hashlib.sha256(raw).hexdigest()
            plain_copy, min_copy = raw_copies
            assert hashlib.sha256(plain_copy.read_bytes()).hexdigest() == src_sha
            assert 0 < len(min_copy.read_bytes()) < len(raw)
            for gz_path in gz_copies:
                decompressed = gzip.decompress(gz_path.read_bytes())
                expected = plain_copy.read_bytes() if gz_path.name == f"{plain_copy.name}.gz" else min_copy.read_bytes()
                assert decompressed == expected
                if gz_path.name == f"{plain_copy.name}.gz":
                    assert hashlib.sha256(decompressed).hexdigest() == src_sha

    def test_mobile_css_horizontal_board_bar_and_no_global_pointer_coarse(self):
        css = (REPO_ROOT / "site_tgach/static/css/style.src.css").read_text(encoding="utf-8")
        for match in re.finditer(r"@media\s*\([^)]*pointer:\s*coarse[^)]*\)\s*\{(.*?)\n\}", css, re.DOTALL):
            block = match.group(1)
            assert "min-height" not in block and "min-width" not in block, (
                "Global touch-target sizing must not live under @media (pointer: coarse)"
            )
        assert "overflow-x: auto !important;" in css
        assert "flex-wrap: nowrap !important;" in css
        assert "overflow-x: clip" in css

    def test_tunnel_script_timestamps_and_8088_banner(self):
        raw = (REPO_ROOT / "start_site_tunnel.ps1").read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8")
        assert "8088 -> 127.0.0.1:8000" in text
        assert "8080 ->" not in text
        assert "Get-Date -Format 'yyyy-MM-dd HH:mm:ss'" in text
        assert "ForEach-Object" in text
        assert "Out-File -FilePath $logPath -Append -Encoding utf8" in text

    def test_touched_site_files_have_no_bot_handler_imports(self):
        bot_import_re = re.compile(
            r"^\s*(?:from\s+(?:main|handlers|ai_manager|delivery_manager)\b|import\s+(?:main|handlers|ai_manager|delivery_manager)\b)",
            re.MULTILINE,
        )
        for rel in ("site_tgach/catbox.py", "site_tgach/main.py"):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            assert not bot_import_re.search(content), f"Forbidden bot import in {rel}"
