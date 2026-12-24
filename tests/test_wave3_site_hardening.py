import json
import logging
import os
import sys
import time
import types
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, NonCallableMock, patch

import pytest

# Evict mocked site_tgach entries left by legacy mock tests.
for _key in list(sys.modules.keys()):
    if _key == "site_tgach" or _key.startswith("site_tgach."):
        _mod = sys.modules[_key]
        if isinstance(_mod, NonCallableMock) or (
            isinstance(_mod, types.ModuleType) and getattr(_mod, "__spec__", None) is None
        ):
            del sys.modules[_key]

import site_tgach.hf_batcher as hf_batcher
import site_tgach.importer as importer
import site_tgach.mtproto_client as mtproto_client
import site_tgach.rss as rss_module
from site_tgach.security import should_trap_bot


# ==============================================================================
# 1. security.py — segment/prefix/exact matching in should_trap_bot
# ==============================================================================
class TestShouldTrapBotPrecision:
    @pytest.mark.parametrize(
        "path",
        [
            "/tag/administrator",
            "/tag/admin",
            "/b/thread/config_discussion",
            "/search?q=mysql",
            "/tag/mysql",
            "/tag/setup_guide",
            "/tag/root_cause",
            "/tag/powershell",
            "/tag/sqlite",
            "/b/thread/_discussion",
            "/b/thread/~notes",
            "/b/thread/wp-cli-guide",
            "/tag/console_gaming",
            "/tag/installation",
            "/tag/dashboard_ui",
            "/b/res/999999.html",
            "/.well-known/apple-app-site-association",
            "/.well-known/security.txt",
            "/robots.txt",
            "/sitemap.xml",
        ],
    )
    def test_legitimate_paths_never_trapped(self, path):
        assert should_trap_bot(path) is False
        assert should_trap_bot(path, user_agent="Googlebot/2.1") is False

    @pytest.mark.parametrize(
        "path",
        [
            "/.env",
            "/api/.env",
            "/.git/config",
            "/.well-known/.env",
            "/wp-admin",
            "/blog/wp-admin",
            "/wp-login.php",
            "/admin",
            "/admin/",
            "/admin/login",
            "/admin.php",
            "/phpmyadmin",
            "/config",
            "/config.php",
            "/xmlrpc.php",
            "/setup",
            "/root",
            "/shell",
            "/sql",
            "/_vti_bin/shtml.exe",
            "/_catalogs/masterpage",
            "/~root",
            "/+CSCOL+/",
            "/dump.sql",
        ],
    )
    def test_malicious_probes_still_trapped(self, path):
        assert should_trap_bot(path) is True
        assert should_trap_bot(path, user_agent="Googlebot/2.1") is True


# ==============================================================================
# 2. importer.py — reply_to_orig int/absent, delete retry, TLS verify, lock scope
# ==============================================================================
class TestImporterHardening:
    @pytest.mark.asyncio
    async def test_process_import_queue_batch_resolves_reply_without_text_ref_and_releases_lock_on_sleep(
        self, isolated_test_db
    ):
        task_id = "task-wave3-1"
        now = time.time()
        async with importer.get_db_connection() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ImportQueue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    original_post_num TEXT,
                    reply_to_original TEXT,
                    publish_at REAL NOT NULL,
                    content TEXT NOT NULL,
                    author_id INTEGER NOT NULL,
                    stream TEXT DEFAULT 'ru',
                    is_op INTEGER DEFAULT 0,
                    thread_title TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ImportRefMap (
                    task_id TEXT NOT NULL,
                    original_post_num TEXT NOT NULL,
                    real_post_num INTEGER NOT NULL,
                    PRIMARY KEY (task_id, original_post_num)
                )
                """
            )
            await conn.execute(
                "INSERT INTO ImportRefMap (task_id, original_post_num, real_post_num) VALUES (?, ?, ?)",
                (task_id, "100", 5000),
            )
            await conn.execute(
                """
                INSERT INTO ImportQueue
                (task_id, board_id, original_post_num, reply_to_original, publish_at, content, author_id, stream, is_op, thread_title, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    "b",
                    "101",
                    "100",
                    now - 10,
                    json.dumps({"text": "No inline quote here", "files": [], "type": "text"}),
                    42,
                    "ru",
                    0,
                    None,
                    now - 10,
                ),
            )
            await conn.execute(
                """
                INSERT INTO ImportQueue
                (task_id, board_id, original_post_num, reply_to_original, publish_at, content, author_id, stream, is_op, thread_title, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    "b",
                    "102",
                    "101",
                    now - 5,
                    json.dumps({"text": "Same-batch reply without text ref", "files": [], "type": "text"}),
                    43,
                    "ru",
                    0,
                    None,
                    now - 5,
                ),
            )
            await conn.commit()

        created_calls = []
        seq = iter([5001, 5002])

        async def fake_create_post(**kwargs):
            created_calls.append(kwargs)
            return next(seq)

        sleep_lock_states = []
        open_conns = 0
        orig_get_conn = importer.get_db_connection

        @asynccontextmanager
        async def tracking_get_conn():
            nonlocal open_conns
            open_conns += 1
            try:
                async with orig_get_conn() as c:
                    yield c
            finally:
                open_conns -= 1

        async def fake_sleep(_delay):
            sleep_lock_states.append((importer.db_lock.locked(), open_conns))

        with patch.object(importer, "get_db_connection", tracking_get_conn), \
             patch.object(importer, "create_post", side_effect=fake_create_post), \
             patch.object(importer, "create_thread_entry", new_callable=AsyncMock), \
             patch.object(importer, "update_thread_last_updated", new_callable=AsyncMock), \
             patch.object(importer, "process_backlinks", new_callable=AsyncMock), \
             patch.object(importer, "get_post_for_broadcast", new_callable=AsyncMock, return_value=None), \
             patch.object(importer.asyncio, "sleep", side_effect=fake_sleep):
            handled = await importer.process_import_queue_batch(None)

        assert handled == 2
        assert created_calls[0]["reply_to"] == 5000
        assert created_calls[1]["reply_to"] == 5001
        assert sleep_lock_states == [(False, 0), (False, 0)]

        async with importer.get_db_connection() as conn:
            async with conn.execute("SELECT COUNT(*) FROM ImportQueue") as cur:
                remaining = (await cur.fetchone())[0]
        assert remaining == 0

    @pytest.mark.asyncio
    async def test_process_import_queue_batch_handles_int_reply_to_orig(self):
        fake_rows = [
            (
                7,
                "task-int",
                "b",
                "201",
                100,  # int, not str
                json.dumps({"text": "Reply with int reply_to_orig", "files": [], "type": "text"}),
                99,
                "ru",
                0,
                None,
            )
        ]

        class FakeCursor:
            def __init__(self, data):
                self._data = list(data)

            async def fetchall(self):
                return list(self._data)

            def __aiter__(self):
                self._iter = iter(self._data)
                return self

            async def __anext__(self):
                try:
                    return next(self._iter)
                except StopIteration:
                    raise StopAsyncIteration

        class FakeConn:
            def execute(self, sql, params=None):
                @asynccontextmanager
                async def _ctx():
                    if "FROM ImportQueue" in sql:
                        yield FakeCursor(fake_rows)
                    elif "GROUP BY task_id" in sql:
                        yield FakeCursor([("task-int", 7000)])
                    elif "json_each" in sql:
                        yield FakeCursor([("100", 7001)])
                    else:
                        yield FakeCursor([])
                return _ctx()

            async def commit(self):
                return None

        @asynccontextmanager
        async def fake_get_conn():
            yield FakeConn()

        create_mock = AsyncMock(return_value=7002)
        with patch.object(importer, "get_db_connection", fake_get_conn), \
             patch.object(importer, "create_post", create_mock), \
             patch.object(importer, "update_thread_last_updated", new_callable=AsyncMock), \
             patch.object(importer, "process_backlinks", new_callable=AsyncMock), \
             patch.object(importer, "_delete_import_queue_ids", new_callable=AsyncMock, return_value=True) as del_mock, \
             patch.object(importer.asyncio, "sleep", new_callable=AsyncMock):
            handled = await importer.process_import_queue_batch(None)

        assert handled == 1
        assert create_mock.call_args.kwargs["reply_to"] == 7001
        del_mock.assert_awaited_once_with([7])

    @pytest.mark.asyncio
    async def test_delete_import_queue_ids_retries_and_logs_error(self, caplog):
        attempts = 0

        @asynccontextmanager
        async def flaky_conn():
            nonlocal attempts
            attempts += 1
            conn = AsyncMock()
            if attempts < 2:
                conn.execute.side_effect = RuntimeError("SQLITE_BUSY")
            yield conn

        with patch.object(importer, "get_db_connection", flaky_conn), \
             patch.object(importer.asyncio, "sleep", new_callable=AsyncMock), \
             caplog.at_level(logging.WARNING, logger="importer"):
            ok = await importer._delete_import_queue_ids([1, 2], max_retries=3)

        assert ok is True
        assert attempts == 2
        assert any("Failed to delete 2 ImportQueue items" in rec.message for rec in caplog.records)

        caplog.clear()

        @asynccontextmanager
        async def broken_conn():
            conn = AsyncMock()
            conn.execute.side_effect = RuntimeError("disk error")
            yield conn

        with patch.object(importer, "get_db_connection", broken_conn), \
             patch.object(importer.asyncio, "sleep", new_callable=AsyncMock), \
             caplog.at_level(logging.ERROR, logger="importer"):
            ok = await importer._delete_import_queue_ids([99], max_retries=2)

        assert ok is False
        assert any("Exhausted retries deleting 1 ImportQueue items" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_safe_request_verifies_tls_by_default_and_respects_opt_out(self, monkeypatch):
        monkeypatch.delenv("IMPORTER_INSECURE_SKIP_VERIFY", raising=False)
        captured = {}

        class DummyResp:
            status_code = 404
            headers = {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class DummyClient:
            def __init__(self, *args, **kwargs):
                captured["client_verify"] = kwargs.get("verify")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, *args, **kwargs):
                return DummyResp()

        class DummyTransport:
            def __init__(self, *args, **kwargs):
                captured["transport_verify"] = kwargs.get("verify")

        imp = importer.ThreadImporter(bot=MagicMock(), file_storage_channel_id=-100)
        imp.client = MagicMock(headers={"user-agent": "UA"}, cookies={"passcode_auth": "secret"})

        with patch.object(importer, "is_safe_url", return_value=True), \
             patch.object(importer.httpx, "AsyncClient", DummyClient), \
             patch.object(importer.httpx, "AsyncHTTPTransport", DummyTransport):
            await imp._safe_request("https://2ch.hk/b/src/123.jpg", retries=1)

        assert captured["client_verify"] is True
        assert captured["transport_verify"] is True

        monkeypatch.setenv("IMPORTER_INSECURE_SKIP_VERIFY", "1")
        captured.clear()
        with patch.object(importer, "is_safe_url", return_value=True), \
             patch.object(importer.httpx, "AsyncClient", DummyClient), \
             patch.object(importer.httpx, "AsyncHTTPTransport", DummyTransport):
            await imp._safe_request("https://2ch.hk/b/src/123.jpg", retries=1)

        assert captured["client_verify"] is False
        assert captured["transport_verify"] is False


# ==============================================================================
# 3. rss.py — HTML stripped before 100-char slicing
# ==============================================================================
class TestRSSHtmlTruncation:
    @pytest.mark.asyncio
    async def test_long_post_does_not_truncate_mid_html_tag(self):
        class MockCursor:
            def __init__(self, rows):
                self._rows = list(rows)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._rows:
                    raise StopAsyncIteration
                return self._rows.pop(0)

        mock_db = MagicMock()
        long_text = ("a" * 98) + "<b>bold text</b>"

        @asynccontextmanager
        async def mock_execute(query, args):
            yield MockCursor([(10, json.dumps({"text": long_text}), 1700000000.0)])

        mock_db.execute = mock_execute
        request = MagicMock()
        request.base_url = "http://testserver/"

        with patch.object(rss_module, "BOARD_CONFIG", {"b": {"name": "Бред"}}), \
             patch.object(rss_module, "get_pool", AsyncMock(return_value=mock_db)):
            resp = await rss_module.generate_rss("b", request)

        xml_str = resp.body.decode("utf-8")
        root = ET.fromstring(xml_str)
        title = root.find("./channel/item/title").text
        desc = root.find("./channel/item/description").text
        assert "<b" not in title
        assert "<b" not in desc
        assert "</b>" not in title
        assert "</b>" not in desc
        assert title == f"#10 {'a' * 98}bo..."
        assert desc == ("a" * 98) + "bo"


# ==============================================================================
# 4. hf_batcher.py — filename sanitization, TLS verification, loop disabled
# ==============================================================================
class TestHFBatcherHardening:
    @pytest.mark.parametrize(
        "bad_name",
        [
            "../etc/passwd",
            "..\\windows\\system32",
            "/etc/passwd",
            "subdir/file.jpg",
            "subdir\\file.jpg",
            "evil\x00.jpg",
            "..",
            ".",
            "my..file.jpg",
        ],
    )
    def test_sanitize_download_filename_rejects_traversal(self, bad_name):
        assert hf_batcher._sanitize_download_filename(bad_name) is None

    def test_sanitize_download_filename_allows_plain_name(self):
        assert hf_batcher._sanitize_download_filename("photo_1.jpg") == "photo_1.jpg"

    @pytest.mark.asyncio
    async def test_download_http_safe_verifies_tls(self, tmp_path):
        captured = {}

        class DummyStream:
            status_code = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def aiter_bytes(self):
                yield b"data"

        class DummyClient:
            def __init__(self, *args, **kwargs):
                captured["client_verify"] = kwargs.get("verify")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, *args, **kwargs):
                return DummyStream()

        class DummyTransport:
            def __init__(self, *args, **kwargs):
                captured["transport_verify"] = kwargs.get("verify")

        out = tmp_path / "file.jpg"
        with patch.object(hf_batcher, "AsyncHTTPTransport", DummyTransport), \
             patch.object(hf_batcher.httpx, "AsyncClient", DummyClient), \
             patch.object(hf_batcher, "write_async_iter_bytes_to_file", new_callable=AsyncMock):
            ok = await hf_batcher._download_http_safe("https://api.telegram.org/file/bot1/x.jpg", str(out))

        assert ok is True
        assert captured["client_verify"] is True
        assert captured["transport_verify"] is True

    @pytest.mark.asyncio
    async def test_process_queue_batch_blocks_traversal_fname_db(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        saved_paths = []

        async def fake_download(_url, lpath):
            saved_paths.append(lpath)
            return True

        mock_bot = MagicMock()
        mock_bot.token = "123:ABC"
        mock_bot.get_file = AsyncMock(return_value=types.SimpleNamespace(file_id="FID1", file_path="photos/x.jpg"))

        with patch.object(hf_batcher, "HF_COOLDOWN_UNTIL", 0), \
             patch.object(hf_batcher.hf_accounts, "get_pair", return_value=("tok", "repo/ds")), \
             patch.object(hf_batcher, "is_hf_repo_available", return_value=True), \
             patch.object(hf_batcher, "get_queue_stats", AsyncMock(return_value=(100, time.time() - 500))), \
             patch.object(hf_batcher, "get_hf_queue_batch", AsyncMock(return_value=["FID1"])), \
             patch.object(hf_batcher, "get_file_details_batch", AsyncMock(return_value={"FID1": {"filename": "../../escaped.jpg"}})), \
             patch.object(hf_batcher, "get_file_owner_id", AsyncMock(return_value=1)), \
             patch.object(hf_batcher.global_bot_pool, "get_bot_by_id", return_value=mock_bot), \
             patch.object(hf_batcher, "_download_http_safe", side_effect=fake_download), \
             patch.object(hf_batcher, "upload_folder_sync", return_value=False):
            await hf_batcher.process_queue_batch()

        assert len(saved_paths) == 1
        resolved = os.path.abspath(saved_paths[0])
        assert os.path.commonpath([os.path.abspath(str(tmp_path)), resolved]) == os.path.abspath(str(tmp_path))
        assert "escaped.jpg" not in resolved
        assert resolved.endswith("FID1.jpg")

    @pytest.mark.asyncio
    async def test_hf_batch_loop_remains_disabled(self):
        assert await hf_batcher.hf_batch_loop() is None


# ==============================================================================
# 5. mtproto_client.py — strict FloodWait seconds parsing
# ==============================================================================
class TestMTProtoFloodWaitParsing:
    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("Telegram says: [420 FLOOD_WAIT_X] - A wait of 42 seconds is required", 42),
            ("420 FLOOD_WAIT_60 on chat 987654321", 60),
            ("420 FLOOD_WAIT 75", 75),
            ("Error 420 retry_after 90", 90),
            ("Error 420 retry after 30", 30),
            ("420 ExportAuthorization failed for user 123456789", 300),
            ("FLOOD_WAIT_X 123456789", 300),
        ],
    )
    def test_extract_flood_wait_seconds_patterns(self, message, expected):
        assert mtproto_client._extract_flood_wait_seconds(RuntimeError(message)) == expected

    def test_extract_flood_wait_seconds_attributes(self):
        class FakeFloodWaitSec(Exception):
            seconds = 45

        class FakeFloodWaitVal(Exception):
            value = 120

        class FakeBoolFloodWait(Exception):
            seconds = True

        assert mtproto_client._extract_flood_wait_seconds(FakeFloodWaitSec("420")) == 45
        assert mtproto_client._extract_flood_wait_seconds(FakeFloodWaitVal("420")) == 120
        assert mtproto_client._extract_flood_wait_seconds(FakeBoolFloodWait("420")) == 300

    @pytest.mark.asyncio
    async def test_download_file_mtproto_saves_exact_flood_wait_seconds(self, tmp_path):
        fake_client = AsyncMock()
        fake_client.download_media.side_effect = RuntimeError(
            "420 FLOOD_WAIT_X on chat 987654321 - A wait of 55 seconds is required"
        )
        saved = []
        now = time.time()

        with patch.object(mtproto_client, "API_ID", "12345"), \
             patch.object(mtproto_client, "API_HASH", "hash"), \
             patch.object(mtproto_client, "_GLOBAL_MTPROTO_FLOOD_UNTIL", 0.0), \
             patch.object(mtproto_client, "_CONNECTION_COOLDOWN", {}), \
             patch.object(mtproto_client, "get_active_client", AsyncMock(return_value=fake_client)), \
             patch.object(mtproto_client, "_save_flood_state", side_effect=saved.append):
            ok = await mtproto_client.download_file_mtproto(
                "12345:TESTTOKEN", "FILEID12345", str(tmp_path / "out.bin")
            )

        assert ok is False
        assert len(saved) == 1
        delta = saved[0] - now
        assert 50 <= delta <= 65
